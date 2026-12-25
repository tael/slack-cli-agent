"""Intake ack stage of RequestPipeline: which turn posts an ack, from which source, and its retraction."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from ..config.channel import channel_is_rich, reply_is_flat
from ..guard.short_call import short_call
from .intake_ack import IntakeAck
from .pipeline_ports import MessageDeleter

if TYPE_CHECKING:
    from ..config.channel import ChannelConfig
    from ..slack.origin_alive import OriginAliveChecker
    from .context import RequestContext
    from .pipeline_deps import AckOptions, PipelineCore
    from .pipeline_flow import TurnFlow
    from .turn_basis import TurnBasisResolver
    from .turn_state import _Turn


class AckTarget(NamedTuple):
    """Where and how a request's first ack posts, for a caller outside the worker."""

    post: Callable[[str], object]


def _slack_ts(ts: str) -> float | None:
    try:
        return float(ts)
    except ValueError:
        return None


@dataclass(frozen=True, kw_only=True)
class AckShared:
    basis: TurnBasisResolver
    flow: TurnFlow
    origin_alive: OriginAliveChecker | None
    transcript_file: Callable[[str, str, Path | None], Path | None] | None
    now: Callable[[], float]


class IntakeAckStage:
    def __init__(self, core: PipelineCore, options: AckOptions, shared: AckShared) -> None:
        self._engine = core.engine
        self._publisher = core.publisher
        self._intake_ack = options.intake_ack
        self._intake_ack_after_sec = options.intake_ack_after_sec
        self._intake_ack_poll_sec = 1.0
        self._main_ack = options.main_ack
        self._ack_claims = options.ack_claims
        self._basis = shared.basis
        self._flow = shared.flow
        self._origin_alive = shared.origin_alive
        self._transcript_file = shared.transcript_file
        self._now = shared.now

    def target(self, ctx: RequestContext) -> AckTarget | None:
        """Where the first ack of `ctx` posts, or None when the worker would open no ack for it.

        Reads and posts nothing, so it can run in a process that only receives events.
        """
        basis = self._basis.resolve(ctx)
        if self._flow.short_call_kind(ctx) or not self.applies(basis.tier, basis.config, basis.delegation):
            return None
        rich = channel_is_rich(basis.config)
        flat = reply_is_flat(basis.config, ctx.ts, ctx.thread_ts)
        publisher = self._publisher
        return AckTarget(post=lambda text: publisher.post_receipt(ctx.channel, ctx.thread_ts, text, rich, flat=flat))

    def watcher(self, turn: _Turn) -> IntakeAck | None:
        """The ack watcher for this request, or None when it does not apply."""
        ctx, config, tier, delegation = turn.ctx, turn.config, turn.tier, turn.delegation
        if short_call(turn.request.engine_env) or not self.applies(tier, config, delegation):
            return None
        checker = self._origin_alive
        engine = self._engine

        def transcript() -> Path | None:
            session_id = turn.request.session_id
            if self._transcript_file is None or not session_id:
                return None
            return self._transcript_file(engine.serving_name(), session_id, turn.workdir)

        return IntakeAck(
            transcript=transcript, read_main=self.main_applies(tier, config, delegation),
            post=self._receipt_poster(turn), after_sec=self._intake_ack_after_sec,
            start=turn.start, now=self._now, poll_sec=self._intake_ack_poll_sec,
            sources=self._flow.ack_sources(turn.tools),
            alive=(lambda: checker.alive(ctx.channel, ctx.ts)) if checker is not None else None,
            claims=self._ack_claims.for_request(ctx.channel, ctx.ts) if self._ack_claims is not None else None,
            origin_at=_slack_ts(ctx.ts),
        )

    def _receipt_poster(self, turn: _Turn) -> Callable[[str], object]:
        ctx = turn.ctx
        return lambda text: self._publisher.post_receipt(ctx.channel, ctx.thread_ts, text, turn.rich, flat=turn.flat)

    def applies(self, tier: str, config: ChannelConfig | None, delegation: bool) -> bool:
        """Whether a turn opens an ack: a delegating turn on the work flow, where the channel allows it."""
        return bool(
            self._intake_ack and (config is None or config.intake_ack)
            and delegation and self._flow.applies(tier, config)
        )

    def main_applies(self, tier: str, config: ChannelConfig | None, delegation: bool) -> bool:
        """Whether this turn gets MAIN_ACK_NOTE and reads its `ACK:` line.

        The prompt and the watcher share this, so the rule is never given where nobody posts it.
        Only claude's transcript is read.
        """
        return (
            self._main_ack and self._engine.serving_name() == "claude"
            and self.applies(tier, config, delegation)
        )

    def retract(self, turn: _Turn) -> int:
        """Deletes the intake ack when the question is gone; returns how many.

        A deleted question leaves no reply, so the ack must not stay behind as
        a lone message with nothing to answer.
        """
        ack = turn.ack
        publisher = self._publisher
        if ack is None or not isinstance(publisher, MessageDeleter) or not ack.posted_ts:
            return 0
        return ack.retract(lambda ts: publisher.delete(turn.ctx.channel, ts))
