"""Slack message to audit row, split into consecutive intervals.

time_breakdown partitions the handler's span up to the engine's return, and
stage_sec the handler's own stages. Neither covers the time before the handler
starts (event delivery, intake, queue, claim) or the work after the engine
returns (finish review, post-processing, the Slack post). This adds those, so
one request's whole wall time from the message's Slack timestamp can be added
up from named intervals, with the rest left visible as residual_sec.

Intervals, in order:
- slack_to_receive_sec: the message's Slack timestamp to the socket handler.
  Includes Slack's own delivery and any clock offset between Slack and this host.
- receive_to_enqueue_sec: socket handler to the job being stored.
- enqueue_to_claim_sec: job stored to the worker starting on it. The queue wait
  and the worker's idle poll.
- claim_to_start_sec: worker start to the handler's own start. Handler entry,
  the thread's turn lock and the pre-turn checks.
- handler_sec: handler start to the engine's return (the request's `elapsed`;
  time_breakdown splits it).
- post_engine_sec: engine's return to the audit row. Finish review, session
  bookkeeping, post-processing, the Slack post and what follows it; stage_sec
  names each.
"""

from __future__ import annotations

from typing import Any

from ..core.context import AUTO_RESUME_KEY, WATCH_FOLLOWUP_KEY, RequestContext
from .stage_marks import StageMarks

#: The stage the engine call ends on; every stage after it is post-engine work.
ENGINE_STAGE = "engine"

INTERVAL_KEYS = (
    "slack_to_receive_sec",
    "receive_to_enqueue_sec",
    "enqueue_to_claim_sec",
    "claim_to_start_sec",
    "handler_sec",
    "post_engine_sec",
)


def pickup_wait_sec(ctx: RequestContext, start: float) -> float | None:
    """Wait before the handler started: message post to start. Unlike the
    top-level queue_wait_sec, which only a requeued request carries, every
    request has this wait, and leaving it out reads as 0.

    A continuation turn's ts is synthetic, anchored on the original message, so
    counting from it would book the earlier turns' run time as queue wait. It
    is counted from the job's enqueue time instead, and is None without one.
    """
    extra = ctx.extra or {}
    anchor: str | float | None = ctx.ts
    if extra.get(AUTO_RESUME_KEY) or extra.get(WATCH_FOLLOWUP_KEY):
        anchor = ctx.enqueued_at
    if anchor is None:
        return None
    try:
        return max(0.0, start - float(anchor))
    except (TypeError, ValueError):
        return None


def e2e_audit(
    ctx: RequestContext, stages: StageMarks, *, start: float, elapsed: float, record_at: float,
) -> dict[str, Any]:
    """The e2e_sec audit item. A value is None when its stamps are missing, and
    residual_sec is then None too: a partial sum would read as a small residual."""
    try:
        posted = float(ctx.ts)
    except (TypeError, ValueError):
        return dict.fromkeys((*INTERVAL_KEYS, "total_sec", "residual_sec"))
    values: dict[str, float | None] = {
        "slack_to_receive_sec": _gap(posted, ctx.received_at),
        "receive_to_enqueue_sec": _gap(ctx.received_at, ctx.enqueued_at),
        "enqueue_to_claim_sec": _gap(ctx.enqueued_at, ctx.claimed_at),
        "claim_to_start_sec": _gap(ctx.claimed_at, start),
        "handler_sec": elapsed,
        "post_engine_sec": stages.after(ENGINE_STAGE) if stages.enabled else None,
    }
    total = record_at - posted
    known = [value for value in values.values() if value is not None]
    complete = len(known) == len(INTERVAL_KEYS)
    out: dict[str, Any] = {key: _round(value) for key, value in values.items()}
    out["total_sec"] = _round(total)
    out["residual_sec"] = _round(total - sum(known)) if complete else None
    return out


def _gap(earlier: float | None, later: float | None) -> float | None:
    return None if earlier is None or later is None else later - earlier


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


__all__ = ["ENGINE_STAGE", "INTERVAL_KEYS", "e2e_audit", "pickup_wait_sec"]
