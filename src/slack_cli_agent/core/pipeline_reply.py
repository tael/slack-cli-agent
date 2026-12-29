"""Reply stage of RequestPipeline: late addenda, silence reruns, guards, recipients and delegation."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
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
    RecipientResolver,
    leading_recipient_bot,
)
from ..guard.rewrite import RewriteLossGuard
from ..guard.watch import (
    WatchPromiseGuard,
    cut_untagged_promise,
)
from ..observability.audit import IncidentKind
from ..prompt.sections import (
    is_silent,
)
from ..session.manager import (
    SessionDecision,
)
from ..slack.gate import ResponseGate
from ..slack.generated_images import ImageUpload
from ..slack.late_addendum import late_addendum_prompt
from .auto_resume import AutoResume
from .context import RequestContext
from .markers import (
    missing_recipient_prompt,
    pick_recipient_tag,
    split_leaked_tags,
    strip_control_tags,
    take_ask_tag,
    take_recipient_tag,
)
from .mcp_routing import encode_servers, select_mcp_servers
from .origin_probe import OriginCheck
from .pipeline_ports import (
    FallbackPair,
)
from .ports import HandleOutcome
from .turn_state import AwaitingState
from .unposted_render import (
    NOTICE_UNPOSTED_RENDER,
    rendered_and_posted,
    rendered_without_posting,
    unposted_render_prompt,
)

if TYPE_CHECKING:
    from ..engine.base import Engine
    from .pipeline_deps import PeopleLookups, PipelineCore, ProfileFacts, ReplyDelivery
    from .turn_state import _Turn

# Same name as the pipeline module so log lines keep their %(name)s.
log = logging.getLogger("slack_cli_agent.core.pipeline")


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

    An engine that reports each call gives the last one directly. Otherwise the
    response usage is the sum over every call in the turn, so it is divided by the
    call count. Later calls are larger, so the result runs slightly below the last
    call and a reset triggers that much later.
    """
    if response.context_tokens is not None:
        return response.context_tokens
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


@dataclass(frozen=True)
class ReplyShared:
    """What the reply stage shares with the other stages of the pipeline."""

    auto_resume: AutoResume
    origin: OriginCheck
    mcp_routing: Mapping[str, Any] | None = None


def resumable(engine: Engine, response: EngineResponse) -> bool:
    # A fallback turn ran on the secondary, which opens a fresh session on
    # every call and drops the per-turn env (FallbackEngine._run_secondary).
    # A rerun there would get "post the same source" with no source in its
    # context and no POST_CHANNEL, so it is not attempted.
    if not isinstance(engine, FallbackPair):
        return True
    return bool(response.engine) and response.engine != engine.secondary.name


def _watch_desc_of(result: Any) -> str:
    detail = result.details.get(WatchPromiseGuard.name) or {}
    return str(detail.get("watch_desc") or "")


def _watch_due_of(result: Any) -> str:
    """Raw `YYYY-MM-DD` string from the `[[WATCH@...]]` tag, if any. Empty
    means no deadline — the same as a plain `[[WATCH: ...]]` tag."""
    detail = result.details.get(WatchPromiseGuard.name) or {}
    return str(detail.get("watch_due") or "")


class ReplyStage:
    def __init__(
        self, *, core: PipelineCore, facts: ProfileFacts, people: PeopleLookups, delivery: ReplyDelivery,
        shared: ReplyShared,
    ) -> None:
        self._audit = core.audit
        self._channels = core.channels
        self._engine = core.engine
        self._guards = core.guard_pipeline
        self._invoker = core.invoker
        self._sessions = core.session_manager
        self._owner_ids = facts.owner_ids
        self._owner_user_id = facts.owner_user_id
        self._mention_table = people.mention_table
        # Reuses asker_is_bot as the is-bot oracle: resolving a RECIPIENT tag
        # needs the same "is this user a bot" lookup for the ASKER→BOT fold and
        # for validating a BOT:id. Forces the leading mention for bot recipients
        # and drops a wrong leading bot-mention from owner/asker replies.
        self._recipient_resolver = RecipientResolver(people.asker_is_bot)
        self._awaiting = delivery.awaiting
        self._consumption = delivery.consumption
        self._delegation_recorder = delivery.delegation_recorder
        self._generated_images = delivery.generated_images
        self._upload_outbox = delivery.upload_outbox
        self._late_addendum = delivery.late_addendum
        self._require_recipient = delivery.require_recipient
        self._auto_resume = shared.auto_resume
        self._mcp_routing = shared.mcp_routing
        self._origin = shared.origin
        self._gate = ResponseGate()

    def skip_absorbed(self, ctx: RequestContext) -> HandleOutcome | None:
        """Done outcome for a queued message an earlier reply already folded in.

        The pre-send recheck folds a message that landed mid-turn into the
        reply it posts, yet that message is still queued as its own request.
        Running it posts the same answer a second time.
        """
        if self._consumption is None or not self._consumption.covers(ctx.channel, ctx.ts):
            return None
        log.info("앞 답에 이미 반영된 말이라 건너뛴다 : %s %s", ctx.channel, ctx.ts)
        self._audit.record(
            "late_addendum_absorbed_skip", channel=ctx.channel, thread_ts=ctx.thread_ts, message_ts=ctx.ts,
        )
        # Done, not silent: the message was answered, in the earlier reply.
        return HandleOutcome(ok=True)

    def absorb_late_addendum(
        self,
        ctx: RequestContext,
        scope: str,
        decision: SessionDecision,
        request: EngineRequest,
        response: EngineResponse,
        turn_calls: list[EngineResponse] | None = None,
        turn: _Turn | None = None,
    ) -> tuple[str, str | None, tuple[str, ...]]:
        # Returns (body to post, previous body, messages the body folds in).
        # previous_body is None unless a re-run happened — the loss-detection guard
        # only runs when it's set. The folded-in messages count as answered only
        # once the body is posted; see commit_absorbed.
        body = response.body
        self._origin.start(ctx)
        if self._late_addendum is None:
            return body, None, ()
        try:
            addendum, absorbed = self._late_addendum.check(
                ctx.channel, ctx.thread_ts, ctx.ts, scope
            )
        except Exception as exc:  # noqa: BLE001 — a failed pre-send recheck must not discard the answer already produced
            log.warning("발송 전 스레드 재확인 실패 : %s", exc)
            return body, None, ()
        if not addendum:
            return body, None, ()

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
            return body, None, ()

        return rerun.body, body, absorbed

    def commit_absorbed(self, ctx: RequestContext, absorbed: tuple[str, ...]) -> None:
        """Lets the queued requests of these messages be skipped, now that their answer is up."""
        if self._consumption is not None:
            self._consumption.mark(ctx.channel, absorbed)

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

    def owner_top_level(self, ctx: RequestContext, principal: Principal) -> bool:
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
        if not is_silent(response.body or "") or not self.owner_top_level(ctx, principal):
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

    def rerun_silences(self, turn: _Turn) -> None:
        """Reruns a silence the turn owes an answer. Those are engine calls of seconds, so they
        get their own stage and settle_session stays the bookkeeping before them."""
        turn.stages.mark("settle_session")
        owed = is_silent(turn.response.body or "")
        response = self._rerun_owner_top_level_silence(
            turn.ctx, turn.principal, turn.request, turn.decision, turn.response)
        turn.response = self._rerun_mentioned_silence(turn.ctx, turn.request, turn.decision, response)
        turn.calls = [turn.response]
        if owed:
            turn.stages.mark("silence_rerun")

    def recover_unposted_render(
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
        if self._origin.gone(ctx):
            return body
        can_rerun = resumable(self._engine, turn_calls[-1])
        posted = False
        if can_rerun:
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
            rerun=can_rerun,
        )
        if posted:
            return body
        return f"{body.rstrip()}\n\n{NOTICE_UNPOSTED_RENDER}"

    def post_generated_images(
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
        upload = self.upload_generated_images(ctx, since, turn_calls, flat)
        if upload is None or upload.ok:
            return body, upload.ts if upload else None
        return f"{body.rstrip()}\n\n{upload.notice}", None

    def upload_generated_images(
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
        claimed: AbstractContextManager[list[Path]] = (
            self._upload_outbox.claim(ctx.key) if self._upload_outbox is not None else nullcontext([])
        )
        with claimed as queued:
            if not images and not queued:
                return None
            # A deleted question gets no answer, and no picture either.
            if self._origin.gone(ctx):
                return None
            thread_ts = None if flat else ctx.thread_ts
            return self._generated_images.upload(ctx.channel, thread_ts, [*images, *queued], queued=bool(queued))

    def apply_guards(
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

    def drop_closing_conflicts(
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

    def apply_ask_tag(
        self, body: str, ctx: RequestContext, *, closing: bool = False,
    ) -> tuple[str, AwaitingState | None]:
        """Strips `[[ASK]]` and works out the awaiting-reply state it (or a
        plain-vocabulary question) implies. Nothing is stored here: the state
        is saved by `commit_awaiting` once the reply is in the thread.

        Runs after guards so the tag is read from the final body, not a
        draft a guard might still rewrite. The state is given whenever a store
        is wired — a turn that isn't waiting on a reply has to clear the
        thread's previous mark, or an old "awaiting" stays stuck on from a
        prior turn that was never resolved. None when no store is wired.
        """
        clean, had_tag = take_ask_tag(body)
        if self._awaiting is None:
            return clean, None
        waiting = not closing and (had_tag or self._gate.asked_back(clean))
        return clean, AwaitingState(waiting=waiting, by="tag" if had_tag else "pattern")

    def commit_awaiting(self, ctx: RequestContext, state: AwaitingState | None) -> None:
        """Saves the awaiting state of a reply that reached the thread."""
        if self._awaiting is None or state is None:
            return
        self._awaiting.set_awaiting(ctx.channel, ctx.thread_ts, state.waiting)
        if state.waiting:
            self._audit.record(
                IncidentKind.AWAITING_REPLY.value, channel=ctx.channel,
                thread_ts=ctx.thread_ts, by=state.by,
            )

    def record_delegation(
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

    def resolve_recipient(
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

    def retry_recipient_tag(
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
        way `resolve_recipient` does.
        """
        self._audit.record(
            IncidentKind.MISSING_RECIPIENT.value, channel=ctx.channel,
            thread_ts=ctx.thread_ts, snippet=body[:300],
        )
        if not resumable(self._engine, response):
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
            body, blocked, recipient = self.resolve_recipient(f"{held.rstrip()}\n{tag}", ctx)
        self._audit.record(
            IncidentKind.MISSING_RECIPIENT_RETRY.value, channel=ctx.channel,
            thread_ts=ctx.thread_ts, attempted=True, ok=rerun.ok, recovered=not blocked,
            tag=tag, reply=(rerun.body or "")[:300],
        )
        return body, blocked, recipient

    def strip_publish_markers(self, body: str, ctx: RequestContext) -> str:
        """Last body pass before publish: strips every leftover `[[...]]`
        marker line so it never reaches the channel.

        Runs after the ASK/NOWATCH tags are taken and the RECIPIENT tag is
        resolved (`resolve_recipient`), so those known markers are already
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
