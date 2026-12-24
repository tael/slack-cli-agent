"""Builds the slow-request report input from a finished turn."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from ..config.channel import ChannelConfig
from ..observability.slow_report import SlowRequestMeta

if TYPE_CHECKING:
    from .context import RequestContext
    from .turn_state import _Turn


def slow_request_meta(turn: _Turn, config: ChannelConfig | None) -> SlowRequestMeta:
    ctx, decision, response = turn.ctx, turn.decision, turn.response
    return SlowRequestMeta(
        elapsed_wall=turn.elapsed,
        mono_elapsed=turn.mono_elapsed,
        # Session records accumulate events across requests; without this,
        # the breakdown covers the whole session, not just this request.
        started=turn.start,
        model=turn.model,
        model_actual=response.model_actual,
        effort=turn.effort,
        num_turns=response.turns,
        reason=response.failure_reason,
        # The engine's own session ID when it returned one: Codex
        # rollout files are named by the thread ID the CLI picked,
        # so the provisional ID would find no transcript at all on
        # the first request of a thread.
        session_id=response.session_id or decision.session_id or "",
        resume=decision.resume,
        engine=response.engine,
        channel=ctx.channel,
        channel_name=config.name if config else ctx.channel,
        text=ctx.text,
        usage=response.usage,
    )


def first_reaction_sec(ctx: RequestContext) -> float | None:
    if ctx.first_reaction_at is None:
        return None
    try:
        return ctx.first_reaction_at - float(ctx.ts)
    except (TypeError, ValueError):
        return None


def queue_wait_sec(ctx: RequestContext) -> float | None:
    if not ctx.requeued or ctx.queued_at is None:
        return None
    try:
        return time.time() - ctx.queued_at
    except TypeError:
        return None
