"""Intake ack stage of RequestPipeline: which turn posts an ack, from which source, and its retraction."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from ..auth.policy import turn_tier
from ..config.channel import channel_is_rich, reply_is_flat
from ..guard.plan_agent import PRESTART_ENV
from ..guard.plan_short import short_call
from .intake_ack import AckFiles, IntakeAck
from .pipeline_ports import MessageDeleter

if TYPE_CHECKING:
    from ..auth.principal import Principal
    from ..config.channel import ChannelConfig
    from ..engine.base import Engine
    from ..engine.tool_selection import ToolSelection
    from ..slack.origin_alive import OriginAliveChecker
    from .ack_claims import AckClaims
    from .context import RequestContext
    from .pipeline import _Turn
    from .pipeline_ports import AccessPolicyPort, ChannelLookupPort, PublisherPort


def prestart_path_of(engine_env: Mapping[str, str]) -> Path | None:
    """The planner prestart result file of a turn; None until its engine env has the path."""
    value = str(engine_env.get(PRESTART_ENV, "")).strip()
    return Path(value) if value else None


class TurnBasis(NamedTuple):
    """What decides a turn's tier, tools and ack, worked out once per request."""

    principal: Principal
    config: ChannelConfig | None
    tier: str
    tools: ToolSelection
    delegation: bool


class AckTarget(NamedTuple):
    """Where and how a request's first ack posts, for a caller outside the worker."""

    post: Callable[[str], object]


def _slack_ts(ts: str) -> float | None:
    try:
        return float(ts)
    except ValueError:
        return None


def _transcript_of_plan(plan: Path | None) -> Path | None:
    """The session transcript a plan file sits beside (guard/plan_start.plan_path)."""
    if plan is None or not plan.name.endswith(".plan.json"):
        return None
    return plan.with_name(plan.name.removesuffix(".plan.json"))


class IntakeAckStageMixin:
    _access: AccessPolicyPort
    _ack_claims: AckClaims | None
    _channels: ChannelLookupPort
    _engine: Engine
    _intake_ack: bool
    _intake_ack_after_sec: float
    _intake_ack_poll_sec: float
    _main_ack: bool
    _now: Callable[[], float]
    _origin_alive: OriginAliveChecker | None
    _plan_file: Callable[[str, str, Path | None], Path | None] | None
    _plan_intake: bool
    _publisher: PublisherPort

    def _plan_flow_on(self, tier: str, config: ChannelConfig | None) -> bool:
        raise NotImplementedError

    if TYPE_CHECKING:
        def _restricted_bot(self, principal: Principal, from_bot: bool) -> bool: ...

        def _tools(
            self, principal: Principal, prompt: str, config: ChannelConfig | None, *, from_bot: bool = False,
        ) -> ToolSelection: ...

        def _can_delegate(self, tools: ToolSelection) -> bool: ...
        def _short_call_kind(self, ctx: RequestContext) -> str: ...

        def _turn_plan_sources(self, tools: ToolSelection) -> list[str]: ...

    def _turn_basis(self, ctx: RequestContext) -> TurnBasis:
        """Who asks, the tier, the tools and whether the turn can delegate.

        The tier is worked out once: the note tells the model which tier it runs as and the
        audit row keeps the same value. Whether the turn can delegate to Agent is part of the
        instructions it is told, so it is settled before the instruction fingerprint.
        """
        # bot_id only when the event had one, so a person's turn calls the same way as before.
        extra = {"bot_id": ctx.bot_id} if ctx.bot_id else {}
        principal = self._access.principal_for(ctx.channel, ctx.user, ctx.ts, **extra)
        config = self._channels.get(ctx.channel)
        tier = turn_tier(
            principal, config,
            full_authority=self._access.is_full_authority(principal),
            delegated=principal.delegated,
            is_bot=self._restricted_bot(principal, ctx.from_bot),
        ).value
        tools = self._tools(principal, ctx.text, config, from_bot=ctx.from_bot)
        return TurnBasis(principal, config, tier, tools, self._can_delegate(tools))

    def ack_target(self, ctx: RequestContext) -> AckTarget | None:
        """Where the first ack of `ctx` posts, or None when the worker would open no ack for it.

        Reads and posts nothing, so it can run in a process that only receives events.
        """
        basis = self._turn_basis(ctx)
        if self._short_call_kind(ctx) or not self._intake_ack_applies(basis.tier, basis.config, basis.delegation):
            return None
        rich = channel_is_rich(basis.config)
        flat = reply_is_flat(basis.config, ctx.ts, ctx.thread_ts)
        publisher = self._publisher
        return AckTarget(post=lambda text: publisher.post_receipt(ctx.channel, ctx.thread_ts, text, rich, flat=flat))

    def _intake_ack_watcher(self, turn: _Turn) -> IntakeAck | None:
        """The ack watcher for this request, or None when it does not apply."""
        ctx, config, tier, delegation = turn.ctx, turn.config, turn.tier, turn.delegation
        if short_call(turn.request.engine_env) or not self._intake_ack_applies(tier, config, delegation):
            return None
        checker = self._origin_alive
        engine, request = self._engine, turn.request

        def plan_path() -> Path | None:
            if self._plan_file is None or not request.session_id:
                return None
            return self._plan_file(engine.serving_name(), request.session_id, turn.workdir)

        main_ack = self._main_ack_applies(tier, config, delegation)
        files = AckFiles(
            transcript=(lambda: _transcript_of_plan(plan_path())) if main_ack else None,
            prestart=lambda: prestart_path_of(turn.request.engine_env),
        )
        return IntakeAck(
            resolve_plan=plan_path, post=self._receipt_poster(turn), after_sec=self._intake_ack_after_sec,
            start=turn.start, now=self._now, poll_sec=self._intake_ack_poll_sec,
            sources=self._turn_plan_sources(turn.tools),
            alive=(lambda: checker.alive(ctx.channel, ctx.ts)) if checker is not None else None,
            files=files,
            claims=self._ack_claims.for_request(ctx.channel, ctx.ts) if self._ack_claims is not None else None,
            origin_at=_slack_ts(ctx.ts),
        )

    def _receipt_poster(self, turn: _Turn) -> Callable[[str], object]:
        ctx = turn.ctx
        return lambda text: self._publisher.post_receipt(ctx.channel, ctx.thread_ts, text, turn.rich, flat=turn.flat)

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
