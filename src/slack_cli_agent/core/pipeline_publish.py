"""Publish stage of RequestPipeline: the engine's answer becomes a draft, a Slack message or a failure notice."""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from ..auth.principal import TrustLevel
from ..config.channel import ChannelConfig, channel_is_rich
from ..observability.audit import IncidentKind
from .auto_resume import AutoResume, take_resume_signal
from .errors import PartialPostError
from .failure_notice import failure_notice
from .markers import is_closing_reply, take_nowatch_tag, take_recipient_tag
from .pipeline_ports import ElapsedFooterPublisher, StatsFooterPublisher
from .ports import HandleOutcome
from .source_state import changed_since_boot
from .tab_check import with_tab_check
from .turn_state import _AnswerFields, _Delivery, _Draft

if TYPE_CHECKING:
    from .context import RequestContext
    from .origin_probe import OriginCheck
    from .pipeline_ack import IntakeAckStage
    from .pipeline_after_post import AfterPost
    from .pipeline_deps import PipelineCore, ProfileFacts, ReplyDelivery
    from .pipeline_footer import TurnInspector
    from .pipeline_record import TurnRecorder
    from .pipeline_reply import ReplyStage
    from .pipeline_watch import WatchFollowUp
    from .turn_state import _Turn

# Same name as the pipeline module so log lines keep their %(name)s.
log = logging.getLogger("slack_cli_agent.core.pipeline")

# Set per request, read by the failure path. A ContextVar, not an attribute: the
# worker handles several requests at once on one pipeline instance.
_answer_posted: contextvars.ContextVar[bool] = contextvars.ContextVar("answer_posted", default=False)

_Posted = TypeVar("_Posted")


def _post_once_more(post: Callable[[], _Posted]) -> _Posted:
    """Runs a post, and once more if it failed before anything went up.

    A post cut off midway is not repeated: its first chunks are already in
    the thread.
    """
    try:
        return post()
    except PartialPostError:
        raise
    except Exception as first:  # noqa: BLE001 - one retry for any send failure, the second one propagates
        log.warning("게시 실패, 한 번 더 시도한다 : %s", first)
        return post()


@dataclass(frozen=True, kw_only=True)
class PublishShared:
    reply: ReplyStage
    watch_follow_up: WatchFollowUp
    inspector: TurnInspector
    origin: OriginCheck
    ack: IntakeAckStage
    auto_resume: AutoResume
    recorder: TurnRecorder
    after_post: AfterPost
    # (engine, session id, cwd the engine ran in) -> session transcript path.
    transcript_file: Callable[[str, str, Path | None], Path | None] | None = None


class PublishStage:
    def __init__(
        self, core: PipelineCore, facts: ProfileFacts, delivery: ReplyDelivery, now: Callable[[], float],
        shared: PublishShared,
    ) -> None:
        self._publisher = core.publisher
        self._audit = core.audit
        self._channels = core.channels
        self._owner_ids = facts.owner_ids
        self._owner_elapsed_footer = facts.owner_elapsed_footer
        self._tool_post_merger = delivery.tool_post_merger
        self._now = now
        self._reply = shared.reply
        self._watch_follow_up = shared.watch_follow_up
        self._inspector = shared.inspector
        self._origin = shared.origin
        self._ack = shared.ack
        self._auto_resume = shared.auto_resume
        self._recorder = shared.recorder
        self._after_post = shared.after_post
        self._transcript_file = shared.transcript_file

    def begin(self) -> None:
        """No answer is up yet for the request this thread now handles."""
        _answer_posted.set(False)

    def draft(self, turn: _Turn) -> _Draft | None:
        """Guards and control tags over the answer. None when it has no settled recipient."""
        ctx = turn.ctx
        body, previous_body, absorbed = self._reply.absorb_late_addendum(
            ctx, turn.scope, turn.decision, turn.request, turn.response, turn.calls,
            turn,
        )
        body, watch_desc, watch_due_raw = self._reply.apply_guards(
            body, ctx, turn.principal, turn.request, turn.decision, previous_body, turn.calls, turn.start,
        )
        closing = is_closing_reply(body)
        if closing:
            body, watch_desc = self._reply.drop_closing_conflicts(body, watch_desc, ctx)
        body, resume = take_resume_signal(body)
        body, awaiting = self._reply.apply_ask_tag(body, ctx, closing=closing)
        # The model ends a reply that needs no watch with `[[NOWATCH]]`; it is a
        # signal, not content. Strip it here, after guards and the ask tag, so
        # it never reaches the channel in any render path.
        body, had_nowatch = take_nowatch_tag(body)
        # Resolve the trailing `[[RECIPIENT:...]]` tag before the generic
        # marker strip: a bot recipient gets its leading mention forced here,
        # and with enforcement on a missing tag withholds the body entirely so
        # the owner never relays an answer to the wrong party. Runs
        # after ASK/NOWATCH are taken so the tag the resolver sees is trailing.
        body, blocked_recipient, recipient = self._reply.resolve_recipient(body, ctx)
        if blocked_recipient:
            body, blocked_recipient, recipient = self._reply.retry_recipient_tag(
                body, ctx, turn.request, turn.decision, turn.response, turn.calls,
            )
        if (blocked_recipient and ctx.user in self._owner_ids and not ctx.from_bot
                and take_recipient_tag(body)[0].strip()):
            # On an owner turn the asker is the owner, so ASKER can't reach a
            # wrong party; publish to the owner rather than drop the body.
            held, _ = take_recipient_tag(body)
            body, blocked_recipient, recipient = self._reply.resolve_recipient(
                f"{held.rstrip()}\n[[RECIPIENT:ASKER]]", ctx)
            self._audit.record(
                IncidentKind.MISSING_RECIPIENT_RETRY.value, channel=ctx.channel,
                thread_ts=ctx.thread_ts, attempted=False, ok=True,
                recovered=not blocked_recipient, tag="owner_fallback",
            )
        if blocked_recipient:
            return None
        return _Draft(
            body=body, watch_desc=watch_desc, watch_due_raw=watch_due_raw,
            closing=closing, had_nowatch=had_nowatch, recipient=recipient, resume=resume,
            awaiting=awaiting, absorbed=absorbed,
        )

    def publish(self, turn: _Turn, draft: _Draft) -> HandleOutcome:
        """Renders the answer for Slack, posts it and books what follows from it."""
        ctx = turn.ctx
        body = self._reply.strip_publish_markers(draft.body, ctx)
        # After the markers are taken: the notice must not sit between the body
        # and a trailing tag the strip reads from the end.
        body = self._reply.recover_unposted_render(body, ctx, turn.request, turn.decision, turn.calls)
        body, image_ts = self._reply.post_generated_images(body, ctx, turn.start, turn.calls, turn.flat)
        body = with_tab_check(body, lambda: self._transcript(turn), turn.start)
        footer_config = self._channels.get(ctx.channel)

        # One value feeds both the ETA line and the stored report_due_at.
        next_check_at = self._watch_follow_up.next_check_at(
            draft.watch_due_raw, draft.watch_desc, turn.run_id, turn.earlier_run_id,
        )
        body = self._watch_follow_up.with_watch_eta(
            body, draft.closing, draft.watch_desc, turn.run_id, turn.earlier_run_id,
            draft.watch_due_raw, next_check_at,
        )
        resume = self._auto_resume.plan(turn, draft.resume, draft.closing, bool(draft.watch_desc))
        body = resume.with_notice(body)
        unfootered_body = body

        def with_footer(text: str) -> str:
            return self._with_footer(turn, footer_config, text)

        body = with_footer(body)
        # Right before the post, confirm the question is still in its thread.
        # If the asker deleted it mid-turn, the intake coordinates now point at
        # whatever thread took its place, and posting there strands the answer
        # among strangers' messages. Only a definite
        # deletion (``alive`` is False) withholds; an unknown (None) publishes,
        # so a lookup hiccup never discards a good answer. The check sits here,
        # last, so no later rewrite step can re-widen the gap it closes.
        turn.stages.mark("post_prep")
        origin_gone = self._origin.gone_before_post(ctx)
        turn.stages.mark("origin_check")
        if origin_gone:
            self._audit.record(
                IncidentKind.ORIGIN_DELETED.value, channel=ctx.channel,
                thread_ts=ctx.thread_ts, snippet=body[:300],
                ack_retracted=self._ack.retract(turn),
            )
            self._recorder.record(turn)
            watching = self._watch_follow_up.follow_up(turn, draft, next_check_at, posted=False)
            return HandleOutcome(ok=True, watching=watching)

        delivery = self._deliver(turn, body, image_ts)
        turn.stages.mark("post")
        # An answer Slack never took would read as said in the next turn's
        # ledger and as training material in the archive.
        if delivery.posted:
            _answer_posted.set(True)
            self._reply.commit_absorbed(ctx, draft.absorbed)
            self._recorder.keep_answer(turn, body, delivery.body)
        self._after_post.audit_handoff_claim(ctx, unfootered_body, turn.response, turn.decision)
        self._reply.record_delegation(ctx, turn.principal, draft.recipient, delivery.parts, delivery.body)
        if delivery.body == body and not turn.fast_path:
            self._after_post.correct(turn, unfootered_body, with_footer, delivery.parts)

        self._recorder.record(
            turn,
            # The format review rewrites a message from this body: on a
            # rich channel Slack only hands back the notification
            # preview, and without the stored body it must not
            # rewrite at all (review/records.py).
            answer=_AnswerFields(body=delivery.body, question=ctx.text, parts=delivery.parts),
            posted=delivery.posted,
        )
        if delivery.posted:
            self._reply.commit_awaiting(ctx, draft.awaiting)
        watching = self._watch_follow_up.follow_up(turn, draft, next_check_at, posted=delivery.posted)
        resumed = resume.commit(delivery.posted, watching)
        self._after_post.report_blocked_tools(turn)
        # The final mark belongs to the worker: it owns queue completion and the
        # buried-message groups, and marking here too duplicates the Slack call
        # and lets the worker's done mark overwrite the watch mark.
        # watching=True keeps the message out of the done state, which would
        # exclude it from catch-up recovery.
        if delivery.error:
            return HandleOutcome(
                ok=True, posted_ts=delivery.ts, watching=watching,
                post_failed=True, failure=f"게시 실패 : {delivery.error}",
            )
        return HandleOutcome(ok=True, posted_ts=delivery.ts, watching=watching, resumed=resumed)

    def _transcript(self, turn: _Turn) -> Path | None:
        session_id = turn.response.session_id or turn.decision.session_id
        if self._transcript_file is None or not session_id:
            return None
        return self._transcript_file(turn.response.engine, session_id, turn.workdir)

    def failed(self, turn: _Turn) -> HandleOutcome:
        ctx, response = turn.ctx, turn.response
        failure = response.failure_reason or "엔진 실행 실패"
        if response.user_facing and response.body.strip():
            try:
                _post_once_more(
                    lambda: self._publisher.post(
                        ctx.channel, ctx.thread_ts, response.body, turn.rich,
                        flat=turn.flat, **turn.broadcast_kwargs,
                    )
                )
            except Exception:  # the engine failure is what this turn records
                log.exception("엔진 실패 안내 게시 실패 : %s %s", ctx.channel, ctx.ts)
        timeout = self._auto_resume.on_timeout(
            turn, lambda t: self._publisher.post_receipt(ctx.channel, ctx.thread_ts, t, turn.rich, flat=turn.flat))
        # Failures spend tokens too.
        self._recorder.record(turn, failure=failure, failure_detail=response.failure_detail)
        self._auto_resume.take_reservation(ctx, turn.start)
        return HandleOutcome(ok=False, failure=failure, resumed=timeout.resumed, answered=timeout.answered)

    def failure_notice(self, ctx: RequestContext, exc: BaseException) -> None:
        """Tells the asker the request failed, so a silent x mark is not all they get.

        Skipped once an answer is already in the thread: a notice under a
        correct answer reads as that answer having failed.
        """
        if _answer_posted.get():
            return
        try:
            notice = failure_notice(exc, ts=ctx.ts, source_changed=changed_since_boot())
            self._publisher.post(ctx.channel, ctx.thread_ts, notice, channel_is_rich(self._channels.get(ctx.channel)))
        except Exception:  # the processing failure is what this turn reports
            log.exception("실패 안내 게시 실패 : %s %s", ctx.channel, ctx.ts)

    def _with_footer(self, turn: _Turn, footer_config: ChannelConfig | None, text: str) -> str:
        # # Waiting time runs from the request message to the post; timing only the
        # # engine would omit queue wait and review/rewrite time.
        publisher = self._publisher
        response = turn.response
        shown_model = self._inspector.footer_model(turn.model, response)
        model_footer = footer_config is None or footer_config.model_footer
        if (
            model_footer and footer_config is not None and footer_config.stats_footer
            and isinstance(publisher, StatsFooterPublisher)
        ):
            # The stats footer already carries the elapsed line.
            extra: dict[str, Any] = {}
            subagents = self._inspector.footer_subagents(response, turn.decision, turn.workdir, turn.start)
            if subagents is not None:
                extra["subagents"] = subagents
            usage_names = self._inspector.footer_tool_usage(response, turn.decision, turn.workdir, turn.start)
            if usage_names is not None:
                extra["tools_used"], extra["tools_blocked"] = usage_names
            failed_names = self._inspector.footer_failed_tools(response, turn.decision, turn.workdir, turn.start)
            if failed_names:
                extra["tools_failed"] = failed_names
            return publisher.apply_stats_footer(
                text, shown_model, turn.rich, elapsed=self._request_total_sec(turn.ctx, turn.elapsed),
                effort=turn.effort, usage=response.usage, **extra)
        # Elapsed goes on before the model line, so the two end up in the
        # same order as in the stats footer and the model-written copy the
        # line regex strips is still at the end when it runs.
        if (
            self._owner_elapsed_footer and turn.principal.trust is TrustLevel.OWNER
            and isinstance(publisher, ElapsedFooterPublisher)
        ):
            text = publisher.apply_elapsed_footer(
                text, turn.rich, elapsed=self._request_total_sec(turn.ctx, turn.elapsed))
        if not model_footer:
            return text
        return publisher.apply_elapsed_model_line(text, shown_model, turn.rich)

    def _request_total_sec(self, ctx: RequestContext, fallback: float) -> float:
        """Falls back to the passed value when ts cannot be read."""
        try:
            total = self._now() - float(ctx.ts)
        except (TypeError, ValueError):
            return fallback
        return max(fallback, total)

    def _deliver(self, turn: _Turn, body: str, image_ts: str | None) -> _Delivery:
        ctx = turn.ctx
        posted_ts = ""
        parts: tuple[str, ...] = ()
        # What the posted message holds. The merger writes the body as is; the
        # publisher turns ```csv blocks into a file note first.
        posted_body = body
        # A file the engine posted itself already sits in the thread as a
        # reply. Writing the answer over it keeps one reply holding both the
        # file and the answer. flat replies go to the channel, not the thread
        # the tool posted into, so they post as usual.
        mergeable = not (turn.flat or turn.fast_path)
        if self._tool_post_merger is not None and mergeable and self._inspector.tool_post_may_exist(turn, image_ts):
            if image_ts:
                # The upload just ran; the thread may not list its message yet.
                posted_ts = self._tool_post_merger.merge(
                    ctx.channel, ctx.thread_ts, turn.start, body, turn.rich, target_ts=image_ts,
                ) or ""
            else:
                posted_ts = self._tool_post_merger.merge(
                    ctx.channel, ctx.thread_ts, turn.start, body, turn.rich,
                ) or ""
            turn.stages.mark("tool_post_merge")
            # The merged answer is the tool's reply itself, one message.
            parts = (posted_ts,) if posted_ts else ()
        if posted_ts:
            return _Delivery(posted=True, ts=posted_ts, parts=parts, body=posted_body)
        error = ""
        try:
            receipt = _post_once_more(
                lambda: self._publisher.post_receipt(
                    ctx.channel, ctx.thread_ts, body, turn.rich,
                    flat=turn.flat, **turn.broadcast_kwargs,
                )
            )
        except Exception as exc:  # the turn is done; only its delivery failed
            log.exception("답 게시 실패 : %s %s", ctx.channel, ctx.ts)
            receipt = None
            error = str(exc) or exc.__class__.__name__
        if receipt is None:
            return _Delivery(posted=False, ts="", parts=(), body=posted_body, error=error)
        return _Delivery(
            posted=True, ts=receipt.parent_ts, parts=receipt.message_ts,
            body=receipt.body or posted_body, error=error,
        )
