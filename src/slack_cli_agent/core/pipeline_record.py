"""What a turn leaves behind: its audit row, its timing, and the stored answer."""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING, Any

from ..config.channel import channel_slug as slug_for
from ..engine.base import (
    CONTEXT_RESET_RAW_KEY,
    MODEL_USAGE_KEY,
    MODEL_USAGE_SESSION_KEY,
    NO_DETAIL,
    TRUNCATED_RAW_KEY,
    EngineResponse,
    FailureDetail,
    model_usage_audit,
)
from ..observability.e2e_timing import e2e_audit, pickup_wait_sec
from ..observability.request_timing import RequestTiming, with_engine_tail
from ..observability.stage_marks import StageMarks
from ..routing.workflow_router import ThreadContext, route
from .audit_execution_path import engine_tail_sec, execution_audit_fields
from .auto_resume import audit_fields as auto_resume_audit_fields
from .auto_resume import is_synthetic_request
from .context import VIA_APP_KEY
from .pipeline_slow import first_reaction_sec, queue_wait_sec
from .turn_contention import turn_contention_fields
from .turn_model_usage import turn_model_usage as _turn_model_usage
from .turn_state import _AnswerFields

if TYPE_CHECKING:
    from .context import RequestContext
    from .pipeline_deps import PipelineCore, ProfileFacts, Records, Seams, TurnInspection
    from .turn_state import _Turn

# Same name as the pipeline module so log lines keep their %(name)s.
log = logging.getLogger("slack_cli_agent.core.pipeline")


def _origin_fields(ctx: RequestContext) -> dict[str, Any]:
    """Who the request came from: `user` alone cannot tell, as a bot may post under the owner's ID."""
    via_app = bool(ctx.bot_id or ctx.extra.get(VIA_APP_KEY))
    return {"from_bot": bool(ctx.from_bot), "via_app": via_app, "synthetic": is_synthetic_request(ctx)}


class TurnRecorder:
    def __init__(
        self, core: PipelineCore, facts: ProfileFacts, inspect: TurnInspection, records: Records, seams: Seams,
    ) -> None:
        self._audit = core.audit
        self._channels = core.channels
        self._call_names = tuple(facts.call_names)
        self._other_bot_names = tuple(facts.other_bot_names)
        self._request_timing = inspect.request_timing
        self._response_archive = records.response_archive
        self._thread_ledger = records.thread_ledger
        self._stage_spans = records.stage_spans
        self._now = seams.now
        self._monotonic = seams.monotonic

    def stage_marks(self, mono_start: float) -> StageMarks:
        return StageMarks(self._monotonic if self._request_timing is not None else None, mono_start)

    def stamp(self) -> float:
        """The clock, read only when a breakdown will use it: an unwired
        pipeline keeps the clock reads it had before."""
        return self._now() if self._request_timing is not None else 0.0

    def record(
        self,
        turn: _Turn,
        *,
        failure: str = "",
        failure_detail: FailureDetail = NO_DETAIL,
        answer: _AnswerFields | None = None,
        # Whether Slack took the answer. Left out where no answer was meant to
        # go up, so a missing key never reads as a failed post.
        posted: bool | None = None,
    ) -> None:
        """The request row of a turn that reached the engine."""
        ctx, decision, response = turn.ctx, turn.decision, turn.response
        model_usage = _turn_model_usage(turn.calls)
        extra: dict[str, Any] = {CONTEXT_RESET_RAW_KEY: turn.context_reset, **_origin_fields(ctx)}
        if posted is not None:
            extra["posted"] = posted
        if turn.timing is not None:
            extra["time_breakdown"] = turn.timing.as_audit_dict()
            extra.update(turn.timing.tool_audit_fields())
            turn.stages.mark("pre_record")
            extra["stage_sec"] = turn.stages.as_audit_dict()
            extra["e2e_sec"] = e2e_audit(
                ctx, turn.stages, start=turn.start, elapsed=turn.elapsed, record_at=self._now())
            if self._stage_spans is not None and posted:
                self._stage_spans.publish(ctx.channel, ctx.ts, turn.start, extra["stage_sec"])
        if turn.context_reset and turn.context_reset_reason:
            extra["context_reset_reason"] = turn.context_reset_reason
        # Left out when unknown, the same way model_actual is, so a missing key
        # never reads as "read".
        if turn.tier:
            extra["tier"] = turn.tier
        if answer is not None:
            extra.update(answer=answer.body, question=answer.question)
            # The answer's own message ts, not the thread parent post()
            # returns: matching on the parent picked a later reply's record
            # when the parent itself was flagged. Every chunk is
            # kept so a review of a later chunk knows it is only a part.
            if answer.parts:
                extra["answer_ts"] = answer.parts[0]
                extra["answer_parts"] = list(answer.parts)
        extra[TRUNCATED_RAW_KEY] = _truncated(response)
        # Absent rather than empty when unknown: an empty value would read as
        # "same as asked" in the troubleshooting table.
        if response.model_actual:
            extra["model_actual"] = response.model_actual
        plan_session = (model_usage.session_id if model_usage else None) or decision.session_id
        model_usage_record = model_usage_audit(model_usage.table) if model_usage else None
        if model_usage_record:
            extra[MODEL_USAGE_KEY] = model_usage_record
            # The session the table counts. After a context reset or a
            # failed run it can differ from the row's session_id, and the
            # rollup subtracts within one session.
            if plan_session:
                extra[MODEL_USAGE_SESSION_KEY] = plan_session
        if failure:
            extra["failure"] = failure
        if failure_detail:
            extra["failure_detail"] = str(failure_detail)
        extra.update(self.route_fields(ctx, decision.resume))
        extra.update(execution_audit_fields(turn.request.interactive_session, response.raw))
        extra.update(auto_resume_audit_fields(ctx), **turn.auto_resume_audit, **turn_contention_fields())
        if turn.ack is not None:
            extra.update(turn.ack.outcome.audit_fields())
        extra.update(turn.fast_path)
        extra.update(turn.eta_card.audit_fields())
        # The answer may already be up; losing the row must not turn it into a failed request.
        try:
            self._audit.record_request(
                channel=ctx.channel,
                thread_ts=ctx.thread_ts,
                message_ts=ctx.ts,
                session_id=decision.session_id,
                resumed=decision.resume,
                model=turn.model,
                effort=turn.effort,
                elapsed=turn.elapsed,
                ok=not failure,
                first_reaction_sec=first_reaction_sec(ctx),
                queue_wait_sec=queue_wait_sec(ctx),
                usage=response.usage.as_audit_dict() if response.usage is not None else None,
                user=ctx.user,
                turns=response.turns,
                **extra,
            )
        except (OSError, sqlite3.Error):
            log.exception("요청 감사 기록 실패")

    def record_unstarted(self, ctx: RequestContext, failure: str) -> None:
        """The row of a request that failed outside the engine call."""
        # No EngineResponse survived the exception that got us here, so
        # turns stays unset (unknown) — never 0, which would claim a real value.
        try:
            self._audit.record_request(
                channel=ctx.channel,
                thread_ts=ctx.thread_ts,
                message_ts=ctx.ts,
                session_id="",
                resumed=False,
                model="",
                effort="",
                elapsed=0.0,
                ok=False,
                user=ctx.user,
                failure=failure,
                **_origin_fields(ctx),
            )
        except Exception as exc:  # noqa: BLE001 — an audit-log failure must not mask the original processing failure
            log.warning("최소 감사 기록 실패 : %s", exc)

    def route_fields(self, ctx: RequestContext, resumed: bool) -> dict[str, Any]:
        """Router fields for the request row and the progress ETA; errors go to `route_error`."""
        try:
            decision = route(
                ctx.text, ctx.channel, ThreadContext(has_prior_bot_reply=resumed),
                call_names=self._call_names, other_bot_names=self._other_bot_names,
            )
        except Exception as exc:  # a router failure must not block the request
            log.warning("라우터 실행 실패", exc_info=True)
            return {"route_error": f"{type(exc).__name__}: {exc}"[:200]}
        return {
            "route_workflow_id": decision.workflow_id, "router_version": decision.router_version,
            "route_reason": decision.reason, "route_matched": decision.matched, **decision.shadow_fields(),
        }

    def time_breakdown(self, turn: _Turn) -> RequestTiming | None:
        if self._request_timing is None:
            return None
        response = turn.response
        try:
            timing = self._request_timing.compute(
                engine=response.engine,
                session_id=response.session_id or turn.decision.session_id or "",
                start=turn.start,
                engine_start=turn.engine_start,
                engine_end=turn.engine_end,
                end=turn.start + turn.elapsed,
                queue_wait_sec=pickup_wait_sec(turn.ctx, turn.start), mono_elapsed=turn.mono_elapsed,
            )
            return with_engine_tail(timing, engine_tail_sec(response.raw or {}))
        except Exception:  # the audit row must still be written
            log.exception("요청 시간 분해에 실패했다")
            return None

    def keep_answer(self, turn: _Turn, body: str, posted_body: str) -> None:
        """Stores a posted answer: `body` for the learning batch, `posted_body` for the next turn's ledger."""
        self._archive_response(turn.ctx, body, turn.response, turn.elapsed)
        self._append_ledger(turn.ctx, posted_body)

    def _archive_response(
        self, ctx: RequestContext, body: str, response: EngineResponse, elapsed: float,
    ) -> None:
        # The message is already sent; an archive failure must not flip this to a failure.
        if self._response_archive is None:
            return
        try:
            self._response_archive.record(
                # Re-read rather than reuse the slug pinned at the start of the
                # request: a rename that lands mid-request already moved the
                # archive directory, and writing the old name recreates the
                # directory that was just emptied.
                channel_slug=slug_for(ctx.channel, self._channels.get(ctx.channel)),
                user=ctx.user,
                thread_ts=ctx.thread_ts,
                question=ctx.text,
                body=body,
                ok=True,
                # Not response.elapsed: some engines (codex) never fill it in.
                elapsed_sec=elapsed,
                turns=response.turns,
            )
        except Exception:
            log.exception("응답 기록에 실패했다")

    def _append_ledger(self, ctx: RequestContext, answer: str) -> None:
        # The answer is already up; a ledger failure must not touch the outcome.
        if self._thread_ledger is None:
            return
        try:
            self._thread_ledger.append(
                ctx.channel, ctx.thread_ts,
                ts=ctx.ts, asker=ctx.user, question=ctx.text, answer=answer,
            )
        except Exception:
            log.warning("스레드 장부 기록에 실패했다", exc_info=True)


def _truncated(response: EngineResponse) -> bool:
    return response.raw.get(TRUNCATED_RAW_KEY) is True
