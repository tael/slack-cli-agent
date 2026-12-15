"""Intake ack stage of RequestPipeline: which turn posts an ack, from which source, and its retraction."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from .intake_ack import IntakeAck
from .pipeline_ports import MessageDeleter

if TYPE_CHECKING:
    from ..config.channel import ChannelConfig
    from ..engine.base import Engine
    from ..slack.origin_alive import OriginAliveChecker
    from .context import RequestContext
    from .pipeline import _Turn
    from .pipeline_ports import PublisherPort


def _transcript_of_plan(plan: Path | None) -> Path | None:
    """The session transcript a plan file sits beside (guard/plan_start.plan_path)."""
    if plan is None or not plan.name.endswith(".plan.json"):
        return None
    return plan.with_name(plan.name.removesuffix(".plan.json"))


class IntakeAckStageMixin:
    _engine: Engine
    _intake_ack: bool
    _intake_ack_after_sec: float
    _intake_ack_poll_sec: float
    _main_ack: bool
    _now: Callable[[], float]
    _origin_alive: OriginAliveChecker | None
    _plan_file: Callable[[str, str, Path], Path | None] | None
    _plan_intake: bool
    _publisher: PublisherPort

    def _plan_flow_on(self, tier: str, config: ChannelConfig | None) -> bool:
        raise NotImplementedError

    def _intake_ack_watcher(
        self, ctx: RequestContext, config: ChannelConfig | None, tier: str, *, start: float,
        post: Callable[[str], object], plan_path: Callable[[], Path | None],
        sources: Sequence[str] = (), delegation: bool = False,
    ) -> IntakeAck | None:
        """The ack watcher for this request, or None when it does not apply."""
        if not self._intake_ack_applies(tier, config, delegation):
            return None
        checker = self._origin_alive
        transcript = (
            (lambda: _transcript_of_plan(plan_path())) if self._main_ack_applies(tier, config, delegation) else None
        )
        return IntakeAck(
            resolve_plan=plan_path, post=post, after_sec=self._intake_ack_after_sec, start=start,
            now=self._now, poll_sec=self._intake_ack_poll_sec, sources=sources,
            alive=(lambda: checker.alive(ctx.channel, ctx.ts)) if checker is not None else None,
            resolve_transcript=transcript,
        )

    def _intake_ack_applies(self, tier: str, config: ChannelConfig | None, delegation: bool) -> bool:
        """The ack comes from the plan, which only a delegating turn on the plan flow has."""
        return bool(
            self._intake_ack and self._plan_intake and self._plan_file is not None
            and (config is None or config.intake_ack)
            and delegation and self._plan_flow_on(tier, config)
        )

    def _main_ack_applies(self, tier: str, config: ChannelConfig | None, delegation: bool) -> bool:
        """Whether this turn gets MAIN_ACK_NOTE and reads its `ACK:` line.

        The prompt and the watcher share this, so the rule is never given where nobody posts it.
        Only claude's transcript is read.
        """
        return (
            self._main_ack and self._engine.serving_name() == "claude"
            and self._intake_ack_applies(tier, config, delegation)
        )

    def _retract_ack(self, turn: _Turn) -> int:
        """Deletes the intake ack when the question is gone; returns how many.

        A deleted question leaves no reply, so the ack must not stay behind as
        a lone message with nothing to answer.
        """
        ack = turn.ack
        publisher = self._publisher
        if ack is None or not isinstance(publisher, MessageDeleter) or not ack.posted_ts:
            return 0
        return ack.retract(lambda ts: publisher.delete(turn.ctx.channel, ts))
