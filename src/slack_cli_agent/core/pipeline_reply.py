"""Reply stage of RequestPipeline: late addenda, silence reruns, guards, delegation and watch registration."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..auth.principal import Principal, TrustLevel
from ..engine.base import (
    EngineRequest,
    EngineResponse,
)
from ..engine.tool_selection import ToolSelection
from ..guard.base import GuardContext
from ..guard.figurative import OUT_ENV as FIGURATIVE_OUT_ENV
from ..guard.figurative import FigurativeGuard, read_precomputed
from ..guard.lineref import BareLineRefGuard, expand_bare_refs
from ..guard.mentions import (
    AddresseeGuard,
    PlainMentionGuard,
    Recipient,
    leading_recipient_bot,
)
from ..guard.rewrite import RewriteLossGuard
from ..guard.watch import (
    WatchPromiseGuard,
    cut_untagged_promise,
    format_watch_time,
    watch_due_at,
    watch_next_check_at,
)
from ..observability.audit import IncidentKind
from ..prompt.sections import (
    is_silent,
)
from ..session.manager import (
    SessionDecision,
)
from ..slack.generated_images import (
    NOTICE_IMAGE_UPLOAD_FAILED,
    ImageUpload,
)
from ..slack.late_addendum import late_addendum_prompt
from .auto_resume import AutoResume, is_synthetic_request, reaction_ts
from .context import WATCH_FOLLOWUP_KEY, RequestContext
from .markers import (
    missing_recipient_prompt,
    pick_recipient_tag,
    split_leaked_tags,
    strip_control_tags,
    take_ask_tag,
    take_recipient_tag,
)
from .mcp_routing import encode_servers, select_mcp_servers
from .origin_probe import OriginProbeMixin
from .pipeline_finish import FinishOutcomeMixin
from .pipeline_finish_review import FinishReviewStageMixin
from .pipeline_ports import (
    FallbackPair,
)
from .ports import HandleOutcome
from .unposted_render import (
    NOTICE_UNPOSTED_RENDER,
    rendered_and_posted,
    rendered_without_posting,
    unposted_render_prompt,
)

if TYPE_CHECKING:
    from ..auth.delegation import DelegationRecorder
    from ..engine.base import Engine
    from ..engine.runner import EngineInvoker
    from ..guard.mentions import RecipientResolver
    from ..guard.pipeline import GuardPipeline
    from ..reliability.watchjobs import WatchJobPort
    from ..reliability.watchresult import WatchResultReader
    from ..session.awaiting import AwaitingPort
    from ..session.manager import SessionManager
    from ..slack.gate import ResponseGate
    from ..slack.generated_images import GeneratedImagePoster
    from ..slack.late_addendum import LateAddendumChecker, ThreadConsumption
    from ..slack.origin_alive import OriginAliveChecker
    from .pipeline import _Turn
    from .pipeline_ports import AuditPort, ChannelLookupPort, ReactionPort

# Same name as the pipeline module so log lines keep their %(name)s.
log = logging.getLogger("slack_cli_agent.core.pipeline")


LAUNCHED_WATCH_DESC = "코드가 발급한 이름으로 띄운 백그라운드 작업"
"""Watch description for work launched without a tag.

Fixed on purpose. The description is interpolated into the check turn's
prompt as an instruction, so putting the request text there would let a
sentence in it become that turn's instruction.
"""


OWNER_TOP_LEVEL_SILENCE_NOTE = (
    "방금 [[침묵]] 으로 끝냈다. 이 채널에서 멘션 없는 최상위 글은 이 봇이 맡는다. "
    "소유자의 최상위 글은 이 봇에게 한 말이다. 다른 봇이나 다른 세션의 일처럼 보여도 넘기지 않는다. "
    "지시, 규칙, 불만이면 원인을 찾아 고치고 이 턴에 결과를 보고한다. "
    "규칙이면 지킬 위치(지침 파일, 코드, 실행 중 작업)에 반영하고 반영한 위치를 쓴다. "
    "이 턴에서 앞서 쓴 텍스트가 있다면 그것은 게시되지 않았다. "
    "필요한 내용이면 지금 최종 답으로 다시 내고, 이미 한 일로 보고하지 않는다. "
    "정말로 답할 내용이 없을 때만 다시 [[침묵]] 을 쓴다."
)


MENTIONED_SILENCE_NOTE = (
    "방금 [[침묵]] 으로 끝냈다. 이 말은 이 봇을 직접 멘션해 한 말이다. "
    "스레드의 앞 대화가 다른 봇과 오간 것이어도 이 말의 수신자는 이 봇이다. "
    "지시면 이 턴에 실행하고 결과를 보고한다. 질문이면 답한다. "
    "이 턴에서 앞서 쓴 텍스트가 있다면 그것은 게시되지 않았다. "
    "필요한 내용이면 지금 최종 답으로 다시 내고, 이미 한 일로 보고하지 않는다. "
    "정말로 답할 내용이 없을 때만 다시 [[침묵]] 을 쓴다."
)


def should_rerun_mentioned_silence(
    body: str, *, from_bot: bool, unaddressed: bool, direct_message: bool,
) -> bool:
    return is_silent(body or "") and not from_bot and not unaddressed and not direct_message


def owns_top_level(*, owner: bool, from_bot: bool, ts: str, thread_ts: str, answer_top_level: bool) -> bool:
    return owner and not from_bot and bool(ts) and ts == thread_ts and answer_top_level


def should_rerun_owner_silence(body: str, **duty: Any) -> bool:
    return is_silent(body or "") and owns_top_level(**duty)


def _per_call_context_tokens(response: EngineResponse) -> int:
    """Per-call context tokens for this turn (input + cache_read + cache_creation).

    Response usage is the sum over every call in the turn, so it is divided by the
    call count. Later calls are larger, so the result runs slightly below the last
    call and a reset triggers that much later.
    """
    usage = response.usage
    if usage is None:
        return 0
    total = (
        int(usage.input_tokens or 0)
        + int(usage.cache_read_tokens or 0)
        + int(usage.cache_creation_tokens or 0)
    )
    calls = response.turns if isinstance(response.turns, int) and response.turns > 0 else 1
    return total // calls



def _watch_desc_of(result: Any) -> str:
    detail = result.details.get(WatchPromiseGuard.name) or {}
    return str(detail.get("watch_desc") or "")


def _watch_due_of(result: Any) -> str:
    """Raw `YYYY-MM-DD` string from the `[[WATCH@...]]` tag, if any. Empty
    means no deadline — the same as a plain `[[WATCH: ...]]` tag."""
    detail = result.details.get(WatchPromiseGuard.name) or {}
    return str(detail.get("watch_due") or "")



class ReplyStageMixin(OriginProbeMixin, FinishReviewStageMixin, FinishOutcomeMixin):
    _audit: AuditPort
    _auto_resume: AutoResume
    _awaiting: AwaitingPort | None
    _channels: ChannelLookupPort
    _consumption: ThreadConsumption | None
    _delegation_recorder: DelegationRecorder | None
    _engine: Engine
    _gate: ResponseGate
    _generated_images: GeneratedImagePoster | None
    _guards: GuardPipeline
    _invoker: EngineInvoker
    _late_addendum: LateAddendumChecker | None
    _mcp_routing: Mapping[str, Any] | None
    _mention_table: Callable[[], Mapping[str, str]]
    _now: Callable[[], float]
    _origin_alive: OriginAliveChecker | None
    _owner_ids: frozenset[str]
    _owner_user_id: str
    _reactions: ReactionPort | None
    _recipient_resolver: RecipientResolver
    _require_recipient: bool
    _sessions: SessionManager
    _turn_failed_tools: Callable[[str, str, Path | None, float], Sequence[str] | None] | None
    _turn_model: Callable[[str, str, Path | None, float], str | None] | None
    _turn_subagents: Callable[[str, str, Path | None, float], Sequence[str] | None] | None
    _turn_tool_usage: Callable[
        [str, str, Path | None, float], tuple[Sequence[str], Sequence[str]] | None
    ] | None
    _watch_eta_sec: float | None
    _watch_queue: WatchJobPort | None
    _watch_results: WatchResultReader

    def _skip_absorbed(self, ctx: RequestContext) -> HandleOutcome | None:
        """Done outcome for a queued message an earlier reply already folded in.

        The pre-send recheck folds a message that landed mid-turn into the
        reply it posts, yet that message is still queued as its own request.
        Running it posts the same answer a second time.
        """
        if self._consumption is None or not self._consumption.covers(ctx.thread_ts, ctx.ts):
            return None
        log.info("앞 답에 이미 반영된 말이라 건너뛴다 : %s %s", ctx.channel, ctx.ts)
        self._audit.record(
            "late_addendum_absorbed_skip", channel=ctx.channel, thread_ts=ctx.thread_ts, message_ts=ctx.ts,
        )
        # Done, not silent: the message was answered, in the earlier reply.
        return HandleOutcome(ok=True)

    def _absorb_late_addendum(
        self,
        ctx: RequestContext,
        scope: str,
        decision: SessionDecision,
        request: EngineRequest,
        response: EngineResponse,
        turn_calls: list[EngineResponse] | None = None,
        turn: _Turn | None = None,
    ) -> tuple[str, str | None]:
        # Returns (body to post, previous body). previous_body is None unless a
        # re-run happened — the loss-detection guard only runs when it's set. If the
        # re-run itself fails, the original body is posted and nothing is marked
        # consumed, since that message still hasn't been answered.
        body = response.body
        self._start_origin_probe(ctx)
        if self._late_addendum is None:
            return body, None
        try:
            addendum, addendum_ts = self._late_addendum.check(
                ctx.channel, ctx.thread_ts, ctx.ts, scope
            )
        except Exception as exc:  # noqa: BLE001 — a failed pre-send recheck must not discard the answer already produced
            log.warning("발송 전 스레드 재확인 실패 : %s", exc)
            return body, None
        if not addendum:
            return body, None

        # The addendum may ask for servers the first message did not.
        widened = select_mcp_servers(
            self._mcp_routing, f"{ctx.text}\n{addendum}", encode_servers(request.mcp_selection),
        )
        rerun = self._invoker.invoke(replace(
            request,
            prompt=late_addendum_prompt(addendum),
            resume=True,
            session_id=decision.session_id,
            mcp_selection=widened,
            interactive_session=False,
        ))
        if turn_calls is not None:
            turn_calls.append(rerun)
        if turn is not None and widened != request.mcp_selection:
            turn.mcp_selection = widened
            turn.request = replace(request, mcp_selection=widened)
            try:
                self._sessions.record_turn(
                    turn.key, decision.session_id,
                    mcp_servers=encode_servers(widened),
                    context_tokens=_per_call_context_tokens(rerun),
                )
            except Exception:  # a failed record must not block the answer
                log.warning("세션 컨텍스트 기록 실패", exc_info=True)
        self._audit.record(
            IncidentKind.LATE_ADDENDUM.value,
            channel=ctx.channel, thread_ts=ctx.thread_ts,
            ok=rerun.ok, added_chars=len(addendum),
        )
        new_body = (rerun.body or "").strip()
        if not rerun.ok or not new_body or is_silent(new_body):
            return body, None

        if self._consumption is not None:
            self._consumption.mark(ctx.thread_ts, addendum_ts)
        return rerun.body, body

    def _rerun_mentioned_silence(
        self,
        ctx: RequestContext,
        request: EngineRequest,
        decision: SessionDecision,
        response: EngineResponse,
    ) -> EngineResponse:
        if not should_rerun_mentioned_silence(
            response.body, from_bot=bool(ctx.from_bot), unaddressed=bool(ctx.unaddressed),
            direct_message=bool(ctx.is_direct_message),
        ):
            return response
        try:
            rerun = self._invoker.invoke(replace(
                request, prompt=MENTIONED_SILENCE_NOTE, resume=True,
                session_id=decision.session_id, interactive_session=False,
            ))
        except Exception:  # a failed rerun leaves the original silence as is
            log.warning("멘션 침묵 재실행 실패", exc_info=True)
            self._audit.record(
                "mentioned_silence_rerun", channel=ctx.channel, thread_ts=ctx.thread_ts,
                ok=False, answered=False,
            )
            return response
        new_body = (rerun.body or "").strip()
        kept = rerun.ok and bool(new_body) and not is_silent(new_body)
        self._audit.record(
            "mentioned_silence_rerun", channel=ctx.channel, thread_ts=ctx.thread_ts,
            ok=rerun.ok, answered=kept,
        )
        return rerun if kept else response

    def _owner_top_level(self, ctx: RequestContext, principal: Principal) -> bool:
        config = self._channels.get(ctx.channel)
        return owns_top_level(
            owner=principal.trust is TrustLevel.OWNER and not principal.delegated,
            from_bot=bool(ctx.from_bot), ts=ctx.ts, thread_ts=ctx.thread_ts,
            answer_top_level=config is None or config.answer_top_level,
        )

    def _rerun_owner_top_level_silence(
        self,
        ctx: RequestContext,
        principal: Principal,
        request: EngineRequest,
        decision: SessionDecision,
        response: EngineResponse,
    ) -> EngineResponse:
        if not is_silent(response.body or "") or not self._owner_top_level(ctx, principal):
            return response
        rerun = self._invoker.invoke(replace(
            request, prompt=OWNER_TOP_LEVEL_SILENCE_NOTE, resume=True,
            session_id=decision.session_id, interactive_session=False,
        ))
        new_body = (rerun.body or "").strip()
        kept = rerun.ok and bool(new_body) and not is_silent(new_body)
        self._audit.record(
            "owner_silence_rerun", channel=ctx.channel, thread_ts=ctx.thread_ts,
            ok=rerun.ok, answered=kept,
        )
        return rerun if kept else response

    def _recover_unposted_render(
        self,
        body: str,
        ctx: RequestContext,
        request: EngineRequest,
        decision: SessionDecision,
        turn_calls: list[EngineResponse],
    ) -> str:
        # A diagram rendered to a local PNG never reaches the thread on its
        # own. One rerun in the same session with the same tools asks for
        # the post; the first answer stays the answer, and the tool post merger
        # writes it over the file message. If the rerun still doesn't post, the
        # body says so, so nobody goes looking for a picture that isn't there.
        # Judged over every call of the turn, failed calls taken off: a post
        # the channel guard refused left nothing in the thread.
        if not rendered_without_posting(turn_calls):
            return body
        # A deleted question gets no answer; the rerun would still put
        # the diagram into whatever thread now holds these coordinates.
        if self._origin_gone(ctx):
            return body
        resumable = self._resumable(turn_calls[-1])
        posted = False
        if resumable:
            log.warning("렌더만 하고 올리지 않았다. 올리게 한다 : %s", ctx.ts)
            rerun = self._invoker.invoke(replace(
                request,
                prompt=unposted_render_prompt(ctx.channel, ctx.thread_ts),
                resume=True,
                session_id=decision.session_id,
                interactive_session=False,
            ))
            # Later steps read what the turn posted; the rerun is part of it.
            # The rerun also spends tokens in the same session, so the audit
            # row takes its usage table too.
            turn_calls.append(rerun)
            posted = rerun.ok and rendered_and_posted(rerun)
        else:
            log.warning("렌더만 하고 올리지 않았다. 대체 엔진 턴이라 다시 돌리지 않는다 : %s", ctx.ts)
        self._audit.record(
            IncidentKind.RENDER_WITHOUT_POST.value,
            channel=ctx.channel, thread_ts=ctx.thread_ts, recovered=posted,
            rerun=resumable,
        )
        if posted:
            return body
        return f"{body.rstrip()}\n\n{NOTICE_UNPOSTED_RENDER}"

    def _post_generated_images(
        self,
        body: str,
        ctx: RequestContext,
        since: float,
        turn_calls: Sequence[EngineResponse],
        flat: bool,
    ) -> tuple[str, str | None]:
        # Codex's image generation leaves the picture on disk; the model
        # doesn't always post it. Uploaded before the answer; the ts of
        # the file message goes to the tool post merger so the answer lands
        # in it.
        upload = self._upload_generated_images(ctx, since, turn_calls, flat)
        if upload is None or upload.ok:
            return body, upload.ts if upload else None
        return f"{body.rstrip()}\n\n{NOTICE_IMAGE_UPLOAD_FAILED}", None

    def _upload_generated_images(
        self,
        ctx: RequestContext,
        since: float,
        turn_calls: Sequence[EngineResponse],
        flat: bool,
    ) -> ImageUpload | None:
        """None when there was nothing to upload or the question is gone."""
        if self._generated_images is None:
            return None
        images = self._generated_images.pending(since, turn_calls)
        if not images:
            return None
        # A deleted question gets no answer, and no picture either.
        if self._origin_gone(ctx):
            return None
        thread_ts = None if flat else ctx.thread_ts
        return self._generated_images.upload(ctx.channel, thread_ts, images)

    def _with_watch_eta(
        self, body: str, closing: bool, watch_desc: str, run_id: str, earlier_run_id: str,
        due_raw: str | None, at: float | None = None,
    ) -> str:
        """Adds the latest time the first watch check runs, so a reply that
        leaves something to wait on always says until when. The check loop
        picks a job only after min_gap has passed and wakes every interval,
        so created + min_gap + interval is the upper bound. `at` is that time
        when the caller already computed it for registration."""
        if self._watch_eta_sec is None or self._watch_queue is None or closing:
            return body
        if not watch_desc and not self._watch_results.launched(self._watch_run_id(run_id, earlier_run_id)):
            return body
        now = self._now()
        if at is None:
            at = watch_next_check_at(watch_due_at(due_raw), now, self._watch_eta_sec)
        return body.rstrip() + f"\n\n> 다음 확인 : {format_watch_time(at, now)} 까지"

    def _can_delegate(self, tools: ToolSelection) -> bool:
        """Tool list has Agent or Task and the engine has subagents: the two
        conditions engine/claude._agent_args uses to send --agents."""
        return tools.can_delegate and self._engine.has_subagents()

    def _with_actual_model(self, turn: _Turn) -> EngineResponse:
        """The response with model_actual read from the transcript when the
        engine's own output did not name the model that ran."""
        response = turn.response
        if response.model_actual or self._turn_model is None:
            return response
        session = response.session_id or turn.decision.session_id or ""
        if not session:
            return response
        try:
            actual = self._turn_model(response.engine or self._engine.name, session, turn.workdir, turn.start)
        except Exception as exc:  # noqa: BLE001 - a missing model name must never drop the answer
            log.warning("실행 모델 조회 실패 : %s", exc)
            return response
        return replace(response, model_actual=actual) if actual else response

    def _footer_subagents(
        self, response: EngineResponse, decision: SessionDecision, workdir: Path | None, start: float,
    ) -> Sequence[str] | None:
        """Subagent names the turn delegated to, for the stats footer. None when
        the engine's transcript can't tell; a failed read must not drop the answer."""
        if self._turn_subagents is None:
            return None
        session = response.session_id or decision.session_id or ""
        if not session:
            return None
        try:
            return self._turn_subagents(response.engine or self._engine.name, session, workdir, start)
        except Exception as exc:  # noqa: BLE001 - a footer must never drop the answer
            log.warning("서브에이전트 푸터 조회 실패 : %s", exc)
            return None

    def _footer_tool_usage(
        self, response: EngineResponse, decision: SessionDecision, workdir: Path | None, start: float,
    ) -> tuple[Sequence[str], Sequence[str]] | None:
        """(called, blocked) tool names for the stats footer; None when unknown."""
        if self._turn_tool_usage is None:
            return None
        session = response.session_id or decision.session_id or ""
        if not session:
            return None
        try:
            return self._turn_tool_usage(response.engine or self._engine.name, session, workdir, start)
        except Exception as exc:  # noqa: BLE001 - a footer must never drop the answer
            log.warning("도구 사용 푸터 조회 실패 : %s", exc)
            return None

    def _tool_post_may_exist(self, turn: _Turn, image_ts: str | None) -> bool:
        """False only when the Claude transcript shows the turn called no tool, so no tool posted a file.

        An engine that reports no tool names, an unreadable transcript, or a
        picture this turn posted itself keeps the lookup.
        """
        response = turn.response
        if image_ts or (response.engine or self._engine.name) != "claude":
            return True
        usage = self._footer_tool_usage(response, turn.decision, turn.workdir, turn.start)
        return usage is None or bool(usage[0] or usage[1])

    def _footer_failed_tools(
        self, response: EngineResponse, decision: SessionDecision, workdir: Path | None, start: float,
    ) -> Sequence[str] | None:
        """Names of tool calls whose result was an error; None when unknown."""
        if self._turn_failed_tools is None:
            return None
        session = response.session_id or decision.session_id or ""
        if not session:
            return None
        try:
            return self._turn_failed_tools(response.engine or self._engine.name, session, workdir, start)
        except Exception as exc:  # noqa: BLE001 - a footer must never drop the answer
            log.warning("실패 도구 푸터 조회 실패 : %s", exc)
            return None

    def _footer_model(self, model: str, response: EngineResponse) -> str:
        """The model that actually ran, not the channel setting."""
        if response.model_actual:
            return response.model_actual
        engine = self._engine
        if isinstance(engine, FallbackPair) and response.engine == engine.secondary.name:
            asked = response.model_asked or "기본 모델"
            return f"{asked} ({response.engine} 대체 실행기)"
        return model

    def _resumable(self, response: EngineResponse) -> bool:
        # A fallback turn ran on the secondary, which opens a fresh session on
        # every call and drops the per-turn env (FallbackEngine._run_secondary).
        # A rerun there would get "post the same source" with no source in its
        # context and no POST_CHANNEL, so it is not attempted.
        engine = self._engine
        if not isinstance(engine, FallbackPair):
            return True
        return bool(response.engine) and response.engine != engine.secondary.name

    def _apply_guards(
        self,
        body: str,
        ctx: RequestContext,
        principal: Principal,
        request: EngineRequest,
        decision: SessionDecision,
        previous_body: str | None = None,
        turn_calls: list[EngineResponse] | None = None,
        start: float | None = None,
    ) -> tuple[str, str, str]:
        # A rewrite rerun is chained at most once — the second guard run
        # (is_rewrite_retry=True) has its own `rerun` ignored, which is what caps
        # this at one retry instead of looping.
        is_owner = principal.trust is TrustLevel.OWNER
        guard_ctx = GuardContext(
            channel=ctx.channel,
            thread_ts=ctx.thread_ts,
            asker_id=ctx.user,
            is_owner=is_owner,
            can_continue=self._auto_resume.can_continue(principal, ctx, start, body),
            owner_user_id=self._owner_user_id,
            mention_names=self._mention_table(),
            request_text=ctx.text,
            previous_body=previous_body,
            recipient_bot_id=leading_recipient_bot(
                body, "" if ctx.user == self._owner_user_id else ctx.user,
                self._recipient_resolver._is_bot,
            ),
            figurative_precomputed=read_precomputed(request.engine_env.get(FIGURATIVE_OUT_ENV)),
        )
        result = self._guards.run(body, guard_ctx)
        if result.rerun is None:
            self._record_guard_incidents(ctx, result.details)
            return result.body, _watch_desc_of(result), _watch_due_of(result)

        # Read off the rerun: a guard that asks for one reports changed=False,
        # so its detail never reaches result.details.
        promise_rerun = result.rerun.reason == "promise_without_watch"
        if promise_rerun:
            self._audit.record(
                IncidentKind.PROMISE_WITHOUT_WATCH.value, channel=ctx.channel,
                thread_ts=ctx.thread_ts, snippet=(body or "")[:300],
            )
        rerun_request = replace(
            request, prompt=result.rerun.rewrite_prompt, resume=True, session_id=decision.session_id,
            interactive_session=False,
        )
        rerun_response = self._invoker.invoke(rerun_request)
        if turn_calls is not None:
            turn_calls.append(rerun_response)
        # A rewrite that comes back silent is a refusal, not a rewrite. Sending
        # it would put the mark itself in the channel, and RewriteLossGuard
        # would then merge it onto the previous body.
        if not rerun_response.ok or is_silent(rerun_response.body):
            self._record_guard_incidents(ctx, result.details)
            body_out = result.body
            # An untagged promise whose rewrite never arrived still must not
            # go out as-is: cut it like a failed retry does.
            if result.rerun.guard_name == BareLineRefGuard.name:
                # No rewrite arrived, so expand the bare numbers here: the
                # sentence then at least says which file and line it means.
                body_out = expand_bare_refs(body_out)
            if result.rerun.guard_name == WatchPromiseGuard.name:
                body_out = cut_untagged_promise(body_out)
                if promise_rerun:
                    self._audit.record(
                        IncidentKind.PROMISE_WITHOUT_WATCH_RETRY_FAILED.value,
                        channel=ctx.channel, thread_ts=ctx.thread_ts, rewrite="none",
                    )
            return body_out, _watch_desc_of(result), _watch_due_of(result)

        retry_ctx = replace(guard_ctx, previous_body=result.body, is_rewrite_retry=True)
        final_result = self._guards.run(rerun_response.body, retry_ctx)
        self._record_guard_incidents(ctx, final_result.details)
        return final_result.body, _watch_desc_of(final_result), _watch_due_of(final_result)

    def _record_guard_incidents(self, ctx: RequestContext, details: Mapping[str, Mapping[str, Any]]) -> None:
        wrong = details.get(AddresseeGuard.name)
        if wrong:
            self._audit.record(
                IncidentKind.WRONG_ADDRESSEE.value, channel=ctx.channel, thread_ts=ctx.thread_ts,
                wrong_target=wrong.get("wrong_target"),
            )
        loss = details.get(RewriteLossGuard.name)
        if loss:
            self._audit.record(
                IncidentKind.REWRITE_LOSS.value, channel=ctx.channel, thread_ts=ctx.thread_ts,
                before_chars=loss.get("before_chars"), after_chars=loss.get("after_chars"),
            )
        plain = details.get(PlainMentionGuard.name)
        if plain:
            self._audit.record(
                IncidentKind.PLAIN_MENTION.value, channel=ctx.channel, thread_ts=ctx.thread_ts,
                names=plain.get("names"),
            )
        if (details.get(WatchPromiseGuard.name) or {}).get("promise_without_watch_retry_failed"):
            self._audit.record(
                IncidentKind.PROMISE_WITHOUT_WATCH_RETRY_FAILED.value,
                channel=ctx.channel, thread_ts=ctx.thread_ts, rewrite="still_promised",
            )
        fig = details.get(FigurativeGuard.name)
        if fig:
            self._audit.record(
                IncidentKind.FIGURATIVE_FIX.value, channel=ctx.channel, thread_ts=ctx.thread_ts,
                mode=fig.get("mode"), fixes=fig.get("fixes"),
                source=fig.get("source"), dropped=fig.get("dropped"), rejected=fig.get("rejected"),
            )

    def _drop_closing_conflicts(
        self, body: str, watch_desc: str, ctx: RequestContext,
    ) -> tuple[str, str]:
        """A closing reply cannot also wait: drops its ASK tag and watch."""
        clean, had_ask = take_ask_tag(body)
        if watch_desc or had_ask:
            self._audit.record(
                IncidentKind.CLOSING_TAG_CONFLICT.value, channel=ctx.channel,
                thread_ts=ctx.thread_ts, watch=watch_desc[:300], ask=had_ask,
            )
        return clean, ""

    def _close_thread(self, ctx: RequestContext) -> None:
        """Releases the thread's pending watches and awaiting state once a
        closing reply is posted. Cleanup failures never undo the post."""
        closed: list[str] = []
        try:
            if self._watch_queue is not None:
                closed = self._watch_queue.close_thread(ctx.channel, ctx.thread_ts)
            if self._awaiting is not None:
                self._awaiting.set_awaiting(ctx.channel, ctx.thread_ts, False)
        except Exception as exc:  # noqa: BLE001 — the answer is already sent
            log.warning("종결 스레드 정리 실패 : %s", exc)
            return
        if self._reactions is not None:
            for msg_ts in closed:
                try:
                    self._reactions.mark_done(ctx.channel, msg_ts)
                except Exception as exc:  # noqa: BLE001 — cosmetic
                    log.error("감시 표식 정리 실패 : 채널 %s, %s", ctx.channel, exc)
            # The root may carry a mark from an earlier watch that was already
            # closed (replaced or merged), so no open row points at it.
            if ctx.thread_ts and ctx.thread_ts not in closed:
                try:
                    self._reactions.clear_watch(ctx.channel, ctx.thread_ts)
                except Exception as exc:  # noqa: BLE001 — cosmetic
                    log.error("루트 감시 표식 정리 실패 : 채널 %s, %s", ctx.channel, exc)
        self._audit.record(
            IncidentKind.THREAD_CLOSED.value, channel=ctx.channel,
            thread_ts=ctx.thread_ts, watches=len(closed),
        )

    def _apply_ask_tag(self, body: str, ctx: RequestContext, *, closing: bool = False) -> str:
        """Strips `[[ASK]]` and records the awaiting-reply state it (or a
        plain-vocabulary question) implies.

        Runs after guards so the tag is read from the final body, not a
        draft a guard might still rewrite. Writes the state unconditionally
        when a store is wired — a turn that isn't waiting on a reply has to
        clear the thread's previous mark, or an old "awaiting" stays stuck
        on from a prior turn that was never resolved.
        """
        clean, had_tag = take_ask_tag(body)
        if self._awaiting is not None:
            waiting = not closing and (had_tag or self._gate.asked_back(clean))
            self._awaiting.set_awaiting(ctx.channel, ctx.thread_ts, waiting)
            if waiting:
                self._audit.record(
                    IncidentKind.AWAITING_REPLY.value, channel=ctx.channel,
                    thread_ts=ctx.thread_ts, by="tag" if had_tag else "pattern",
                )
        return clean

    def _record_delegation(
        self,
        ctx: RequestContext,
        principal: Principal,
        recipient: Recipient | None,
        posted: Sequence[str],
        body: str,
    ) -> None:
        """Writes the posted ts into the delegation ledger when the owner's
        own turn just addressed a bot.

        Only the owner's turn writes a delegation. A delegated turn writes
        only a kind=reply row back to the bot that started it, which no
        receiver treats as a delegation, so a delegation cannot chain. A
        bot mentioned inside a reply to the owner is not a hand-over; only a
        resolved bot recipient is. The answer is already up, so a write
        failure is logged and the turn stays a success.
        """
        if self._delegation_recorder is None or recipient is None or recipient.kind != "bot":
            return
        if posted and principal.delegated:
            # A delegated turn handing its result back to the bot that
            # delegated it. Recorded as kind=reply with origin_ts = the
            # delegating message, so the delegator can open execution tools
            # for this one result message only. Any delegated turn writes this
            # row, including the delegator's own reply turn. It opens nothing by
            # itself: a plain receiver ignores kind=reply rows, and the
            # delegator accepts one only when origin_ts is a kind-less
            # owner-turn row in its own ledger. A reply row answering a
            # reply row therefore opens nothing (DelegationLedger.lookup).
            if not ctx.user or recipient.bot_id != ctx.user:
                return
            try:
                n = self._delegation_recorder.record(
                    ctx.channel, ctx.thread_ts, ctx.ts, tuple(posted), recipient.bot_id,
                    scope=body, kind="reply",
                )
            except Exception:
                log.exception("위임 회신을 원장에 적지 못했다 : %s", ctx.ts)
                return
            if n:
                self._audit.record(
                    IncidentKind.DELEGATION_RECORDED.value, channel=ctx.channel,
                    thread_ts=ctx.thread_ts, message_ts=ctx.ts, to=recipient.bot_id,
                    # AuditLog.record's first parameter is itself named kind, so the
                    # keyword cannot be reused here without a TypeError.
                    posted=list(posted), delegation_kind="reply",
                )
            return
        if not posted or principal.trust is not TrustLevel.OWNER:
            return
        if not ctx.user or ctx.user not in self._owner_ids:
            return
        try:
            n = self._delegation_recorder.record(
                ctx.channel, ctx.thread_ts, ctx.ts, tuple(posted), recipient.bot_id, scope=body,
            )
        except Exception:
            log.exception("위임 원장에 적지 못했다 : %s", ctx.ts)
            return
        if n:
            self._audit.record(
                IncidentKind.DELEGATION_RECORDED.value, channel=ctx.channel,
                thread_ts=ctx.thread_ts, message_ts=ctx.ts, to=recipient.bot_id,
                posted=list(posted),
            )

    def _resolve_recipient(
        self, body: str, ctx: RequestContext,
    ) -> tuple[str, bool, Recipient | None]:
        """Resolves the trailing `[[RECIPIENT:...]]` tag into a concrete
        recipient and forces the leading mention a bot recipient needs to be
        notified.

        Returns `(body, blocked, recipient)`. When the tag names a bot (or an ASKER that
        turns out to be a bot), the body comes back with a `<@id>` prefix and
        any wrong leading bot-mention stripped. When there is no resolvable
        recipient and enforcement is on, `blocked=True` tells `handle` to
        withhold the body and post the notice instead. With enforcement
        off the tag is still stripped and the body published as-is, so an
        unconfigured bot never falls silent over a missing tag.
        """
        # The owner is never a bot; skipping it keeps owner turns free of a
        # users.info round trip now that an untagged reply also checks the asker.
        asker = "" if ctx.user == self._owner_user_id else ctx.user
        clean, recipient = self._recipient_resolver.resolve(body, asker)
        if recipient is None and self._require_recipient:
            # Hand back the original body so the audit snippet shows what was
            # withheld; it is not published on this path.
            return body, True, None
        return clean, False, recipient

    def _retry_recipient_tag(
        self,
        body: str,
        ctx: RequestContext,
        request: EngineRequest,
        decision: SessionDecision,
        response: EngineResponse,
        turn_calls: list[EngineResponse],
    ) -> tuple[str, bool, Recipient | None]:
        """Asks the model once more for just the recipient tag of a reply that
        came back without one.

        The body stays with the code; only the tag is taken from the rerun, so
        a rerun that rewrites the answer can't change what is posted. The
        rerun has every tool forbidden: it resumes the same session, and the
        first turn may already have filed a ticket or sent a message that a
        tool-carrying rerun could repeat. Returns `(body, blocked, recipient)` the same
        way `_resolve_recipient` does.
        """
        self._audit.record(
            IncidentKind.MISSING_RECIPIENT.value, channel=ctx.channel,
            thread_ts=ctx.thread_ts, snippet=body[:300],
        )
        if not self._resumable(response):
            # A fallback turn's secondary opens a fresh session that never saw
            # the answer, so it has nothing to choose a recipient for.
            self._audit.record(
                IncidentKind.MISSING_RECIPIENT_RETRY.value, channel=ctx.channel,
                thread_ts=ctx.thread_ts, attempted=False, ok=False, recovered=False, tag=None,
            )
            return body, True, None
        rerun = self._invoker.invoke(replace(
            request,
            prompt=missing_recipient_prompt(),
            resume=True,
            session_id=decision.session_id,
            tools=ToolSelection.forbid_all(),
            interactive_session=False,
        ))
        turn_calls.append(rerun)
        tag = pick_recipient_tag(rerun.body) if rerun.ok else None
        blocked = True
        recipient: Recipient | None = None
        if tag:
            # Drop a tag the first pass could not resolve (a BOT: id that is no
            # bot) before appending the new one; left in place it would be
            # read again instead of the choice just made.
            held, _ = take_recipient_tag(body)
            body, blocked, recipient = self._resolve_recipient(f"{held.rstrip()}\n{tag}", ctx)
        self._audit.record(
            IncidentKind.MISSING_RECIPIENT_RETRY.value, channel=ctx.channel,
            thread_ts=ctx.thread_ts, attempted=True, ok=rerun.ok, recovered=not blocked,
            tag=tag, reply=(rerun.body or "")[:300],
        )
        return body, blocked, recipient

    def _strip_publish_markers(self, body: str, ctx: RequestContext) -> str:
        """Last body pass before publish: strips every leftover `[[...]]`
        marker line so it never reaches the channel.

        Runs after the ASK/NOWATCH tags are taken and the RECIPIENT tag is
        resolved (`_resolve_recipient`), so those known markers are already
        gone. A declared marker left over is a leak (`control_tag_leak`), an
        undeclared one is `unknown_tag`; both are logged, not silently eaten.
        """
        body, dropped = strip_control_tags(body)
        known, unknown = split_leaked_tags(dropped)
        # A declared marker still here means its own handler missed it:
        # e.g. a mid-body RECIPIENT, or a WATCH_DONE outside a watch check.
        if known:
            self._audit.record(
                IncidentKind.CONTROL_TAG_LEAK.value,
                channel=ctx.channel,
                thread_ts=ctx.thread_ts,
                tags=known,
            )
        if unknown:
            self._audit.record(
                IncidentKind.UNKNOWN_TAG.value,
                channel=ctx.channel,
                thread_ts=ctx.thread_ts,
                tags=unknown,
            )
        return body

    def _earlier_launch_note(self, earlier_run_id: str) -> str:
        """Tells a post-reset retry that the attempt before it already started
        background work, or "" when it started none."""
        if not earlier_run_id or not self._watch_results.launched(earlier_run_id):
            return ""
        path = self._watch_results.path_for(earlier_run_id)
        return (
            "앞선 시도가 이 요청의 백그라운드 작업을 이미 시작했다. "
            f"결과 파일 : {path}\n"
            "같은 작업을 다시 시작하지 말고 이 파일로 진행 상황을 확인해 답해라."
        )

    def _watch_run_id(self, run_id: str, earlier_run_id: str) -> str:
        """Which result file the watch should read after a possible reset.

        The retry's own file wins when it launched work. Otherwise the earlier
        attempt's file is the only work running for this request, and the
        retry's name points at a file that will never appear.
        """
        if not earlier_run_id or self._watch_results.launched(run_id):
            if earlier_run_id and self._watch_results.launched(earlier_run_id):
                log.warning(
                    "세션 리셋 전후 두 시도가 모두 백그라운드 작업을 띄웠다 : %s, %s",
                    earlier_run_id, run_id,
                )
            return run_id
        if self._watch_results.launched(earlier_run_id):
            return earlier_run_id
        return run_id

    def _watch_desc_for_launched(self, workdir: Path, run_id: str) -> str:
        """What to watch when the engine launched background work but emitted
        no tag."""
        if not self._watch_results.launched(run_id):
            return ""
        return LAUNCHED_WATCH_DESC

    def _origin_gone(self, ctx: RequestContext) -> bool:
        """Whether the question is definitely deleted. A watch follow-up has no
        Slack message behind its ts, so the lookup would always read as gone."""
        if is_synthetic_request(ctx):
            return False
        return self._origin_alive is not None and self._origin_alive.alive(ctx.channel, ctx.ts) is False

    def _register_watch(
        self, ctx: RequestContext, principal: Principal, description: str,
        workdir: Path, run_id: str, due_at: float | None = None,
        report_due_at: float | None = None,
    ) -> bool:
        if self._watch_queue is None:
            return False
        followup_step = int((getattr(ctx, "extra", None) or {}).get(WATCH_FOLLOWUP_KEY) or 0)
        followup = followup_step > 0
        before = self._open_watch_msg_ts(ctx)
        try:
            self._watch_queue.enqueue(
                ctx.channel, ctx.thread_ts, description,
                # A watch follow-up's ts is no message: no marks, no deletion check.
                # A resume step marks the origin message, which the worker also marks.
                msg_ts="" if followup else reaction_ts(ctx), trust=principal.trust,
                # Kept so the check turn runs as the person who registered it.
                # The follow-up flag carries the one-per-chain cap forward.
                extra={
                    **({"user": ctx.user} if ctx.user else {}),
                    **({WATCH_FOLLOWUP_KEY: followup_step} if followup else {}),
                } or None,
                # Pinned here rather than recomputed at check time: the channel
                # config can change in between, and the result of the work sits
                # under the directory the request actually ran in.
                workdir=str(workdir),
                run_id=run_id,
                due_at=due_at,
                **({"report_due_at": report_due_at} if report_due_at is not None else {}),
            )
        except Exception as exc:  # noqa: BLE001 — the answer is already sent; a retry on this failure would double-post it
            log.warning("감시 등록 실패 : %s", exc)
            return False
        log.info("감시 등록 : %s", description[:80])
        self._settle_replaced_watches(ctx, before)
        return True

    def _open_watch_msg_ts(self, ctx: RequestContext) -> list[str]:
        lister = getattr(self._watch_queue, "open_msg_ts", None)
        if lister is None:
            return []
        try:
            return list(lister(ctx.channel, ctx.thread_ts))
        except Exception as exc:  # noqa: BLE001 — cosmetic lookup
            log.warning("기존 감시 표식 조회 실패 : 채널 %s, %s", ctx.channel, exc)
            return []

    def _settle_replaced_watches(self, ctx: RequestContext, before: list[str]) -> None:
        """Enqueue closes earlier watches of the thread (replace or merge) without
        touching Slack, so their watch marks are replaced by the final mark here."""
        if self._reactions is None or self._watch_queue is None:
            return
        for msg_ts in before:
            try:
                if msg_ts == reaction_ts(ctx) or self._watch_queue.active_watch(ctx.channel, msg_ts):
                    continue
                self._reactions.mark_done(ctx.channel, msg_ts)
            except Exception as exc:  # noqa: BLE001 — cosmetic
                log.error("대체된 감시 표식 정리 실패 : 채널 %s, %s", ctx.channel, exc)

