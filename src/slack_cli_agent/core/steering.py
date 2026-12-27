"""Decides at intake whether a message becomes steering for the turn running on its thread."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..auth.policy import AccessPolicy, turn_tier
from ..auth.principal import Principal, TrustLevel
from ..config.channel import ChannelConfig
from ..guard import steering
from ..jobs.ports import JobQueue
from .context import RequestContext

log = logging.getLogger(__name__)

# (channel, thread_ts) -> the thread waits for an answer to a question the bot asked
AwaitingCheck = Callable[[str, str], bool]
# (channel, user, bot_id) -> the sender is a trusted delegate bot
TrustedCheck = Callable[[str, str, str], bool]


@dataclass(frozen=True)
class SteeringPorts:
    queue: JobQueue
    policy: AccessPolicy
    channel_config: Callable[[str], ChannelConfig | None]
    trusted: TrustedCheck
    awaiting: AwaitingCheck | None = None


class SteeringIntake:
    def __init__(self, ports: SteeringPorts, steer_dir: Path, *, enabled: bool = True) -> None:
        self._queue = ports.queue
        self._steer_dir = steer_dir
        self._policy = ports.policy
        self._channel_config = ports.channel_config
        self._trusted = ports.trusted
        self._awaiting = ports.awaiting
        self._enabled = enabled

    def offer(self, ctx: RequestContext) -> bool:
        """Records the message in the running turn's inbox. False leaves it to the next turn.

        The job stays queued either way; this only adds a second route to the model.
        """
        if not self._enabled or not ctx.text.strip() or ctx.files or ctx.missed_files or ctx.unfurl_attachments:
            return False
        config = self._channel_config(ctx.channel)
        if config is not None and not config.mid_turn_steering:
            return False
        if not self._sender_ok(ctx):
            return False
        try:
            running = self._queue.running_job(ctx.channel, ctx.thread_ts)
            if running is None or running.context.ts == ctx.ts:
                return False
            if not self._same_steerable_tier(ctx, running.context, config):
                return False
            if self._awaiting is not None and self._awaiting(ctx.channel, ctx.thread_ts):
                return False
            return steering.append(
                steering.inbox_file(self._steer_dir, running.id),
                steering.SteerEntry(ctx.channel, ctx.thread_ts, ctx.ts, ctx.user or ctx.bot_id, ctx.text),
            )
        except (OSError, sqlite3.Error, ValueError):
            log.warning("진행 중 턴에 메시지를 전하지 못했다 : %s:%s", ctx.channel, ctx.ts, exc_info=True)
            return False

    def _sender_ok(self, ctx: RequestContext) -> bool:
        if self._trusted(ctx.channel, ctx.user, ctx.bot_id):
            return True
        return self._policy.principal_for(ctx.channel, ctx.user).trust is TrustLevel.OWNER

    def _same_steerable_tier(
        self, incoming: RequestContext, running: RequestContext, config: ChannelConfig | None,
    ) -> bool:
        """The message must get, on its own, the tier the running turn has: injection never lends a higher one."""
        running_as, incoming_as = self._principal(running), self._principal(incoming)
        running_tier = self._tier_value(running_as, config)
        return (
            running_tier in steering.ELIGIBLE_TIERS
            and running_tier == self._tier_value(incoming_as, config)
            and running_as.profile_editor == incoming_as.profile_editor
        )

    def _principal(self, ctx: RequestContext) -> Principal:
        extra = {"bot_id": ctx.bot_id} if ctx.bot_id else {}
        return self._policy.principal_for(ctx.channel, ctx.user, ctx.ts, **extra)

    def _tier_value(self, principal: Principal, config: ChannelConfig | None) -> str:
        return turn_tier(
            principal, config,
            full_authority=self._policy.is_full_authority(principal),
            delegated=principal.delegated,
        ).value
