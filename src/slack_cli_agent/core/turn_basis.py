"""What decides a turn's tier, tools and ack: who asks, where, and what the turn may use."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, NamedTuple

from ..auth.policy import turn_tier
from ..auth.principal import Principal, TrustLevel
from ..config.channel import ChannelConfig
from ..engine.tool_selection import ToolSelection
from .context import RequestContext
from .turn_decisions import can_delegate

if TYPE_CHECKING:
    from ..auth.tools import ToolPolicy
    from .pipeline_deps import PipelineCore


class TurnBasis(NamedTuple):
    """What decides a turn's tier, tools and ack, worked out once per request."""

    principal: Principal
    config: ChannelConfig | None
    tier: str
    tools: ToolSelection
    delegation: bool


class TurnBasisResolver:
    def __init__(
        self, core: PipelineCore, tool_policy: ToolPolicy | None, asker_is_bot: Callable[[str], bool],
    ) -> None:
        self._access = core.access_policy
        self._channels = core.channels
        self._engine = core.engine
        self._tool_policy = tool_policy
        self._asker_is_bot = asker_is_bot

    def resolve(self, ctx: RequestContext) -> TurnBasis:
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
        return TurnBasis(principal, config, tier, tools, can_delegate(self._engine, tools))

    def _restricted_bot(self, principal: Principal, from_bot: bool) -> bool:
        """Whether this asker is a bot held to the bot tier.

        A controller bot (profile controller_user_ids) is treated like an
        ordinary user of the channel: the same operators list, "*" included,
        the same tools and tier a person gets there. Only other bots stay on
        the read-only bot tier.
        A delegated turn is decided before this and keeps its own tier.
        """
        if principal.trust is TrustLevel.OWNER or principal.is_controller:
            return False
        return bool(from_bot or self._asker_is_bot(principal.user_id))

    def _tools(
        self, principal: Principal, prompt: str, config: ChannelConfig | None,
        *, from_bot: bool = False,
    ) -> ToolSelection:
        if self._tool_policy is None:
            return ToolSelection.unrestricted()
        # The bot check only matters off the owner path: operators never
        # names a bot. The event's bot_id decides first; the users_info lookup
        # reads a failed call as "a person", so it only adds a bot the event
        # did not mark.
        is_bot = self._restricted_bot(principal, from_bot)
        return ToolSelection.from_names(
            self._tool_policy.tool_list_for(
                principal, prompt=prompt, skills_enabled=bool(config and config.skills),
                asker_is_bot=is_bot,
            ),
            lookups=self._tool_policy.lookups_for(principal, asker_is_bot=is_bot),
        )
