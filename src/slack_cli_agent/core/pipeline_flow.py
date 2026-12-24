"""The plan flow of a turn: whether it runs, whether it is a short call, and what the delegation hooks read."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ..config.channel import ChannelConfig
from ..engine.base import Engine
from ..engine.tool_selection import ToolSelection
from ..guard import main_direct
from ..guard.delegation import AGENT_DELEGATION_ENV
from ..guard.short_call import SHORT_CALL_ENV
from ..guard.short_call import kind as short_kind
from ..guard.skill_scan import scan_skills
from ..prompt.sections import flow_applies
from ..session.awaiting import AwaitingPort
from .context import RequestContext, is_continuation
from .errors import ConfigError
from .pipeline_ports import AgentTableEngine
from .turn_decisions import can_delegate

if TYPE_CHECKING:
    from .pipeline_deps import PlanOptions, ProfileFacts


def workers_of(engine: Engine) -> Mapping[str, Any]:
    """The subagents of the engine's profile by name; empty on a test double."""
    if not isinstance(engine, AgentTableEngine):
        return {}
    try:
        agents = engine.agent_table()
    except (AttributeError, ConfigError):
        return {}
    return agents if isinstance(agents, Mapping) else {}


class TurnFlow:
    def __init__(self, engine: Engine, facts: ProfileFacts, plan: PlanOptions, awaiting: AwaitingPort | None) -> None:
        self._engine = engine
        self._call_names = tuple(facts.call_names)
        self._plan_gate_responses = plan.plan_gate_responses
        self._main_direct_reads = plan.main_direct_reads
        self._plan_skills_dir = plan.plan_skills_dir
        self._awaiting = awaiting

    def applies(self, tier: str, config: ChannelConfig | None) -> bool:
        """The flow is on for the profile and FlowSection applies (same flow_applies)."""
        chat = config is not None and (config.chat == "active" or config.mode == "chat")
        return self._plan_gate_responses > 0 and flow_applies(tier, chat=chat)

    def env(
        self,
        tier: str,
        config: ChannelConfig | None,
        tools: ToolSelection | None = None,
        routed: tuple[RequestContext, bool] | None = None,
    ) -> dict[str, str]:
        """What the hooks read on a delegating turn of the plan flow: whether it is a short call.

        `routed` is the request and whether its session resumes. A continuation that resumes
        its session is never a short call.
        """
        if tools is None or not can_delegate(self._engine, tools) or not self.applies(tier, config):
            return {}
        if routed is not None and routed[1] and is_continuation(routed[0]):
            return {}
        return self._short_call_env(routed)

    def _short_call_env(self, routed: tuple[RequestContext, bool] | None) -> dict[str, str]:
        kind = self.short_call_kind(routed[0]) if routed is not None else ""
        return {SHORT_CALL_ENV: kind} if kind else {}

    def short_call_kind(self, ctx: RequestContext) -> str:
        """"" is an ordinary request, as is a message that may answer the bot's pending question or carries files."""
        kind = "" if ctx.files else short_kind(ctx.text, self._call_names)
        if not kind or self._awaiting is None:
            return kind
        return "" if self._awaiting.is_awaiting(ctx.channel, ctx.thread_ts) else kind

    def ack_sources(self, tools: ToolSelection) -> list[str]:
        """Tool names then skill names, without repeats: the systems an ack may name."""
        skills = scan_skills(self._plan_skills_dir) if self._plan_skills_dir is not None else []
        return list(dict.fromkeys([*tools.names, *(s["name"] for s in skills)]))

    def delegation_env(self, tools: ToolSelection, tier: str = "") -> dict[str, str]:
        """AGENT_DELEGATION for the guard hooks, set when can_delegate, and
        MAIN_DIRECT_ENV on a single-loop turn."""
        if not can_delegate(self._engine, tools):
            return {}
        agents = workers_of(self._engine)
        env = {AGENT_DELEGATION_ENV: ",".join(agents) or "1"}
        if main_direct.applies(self._main_direct_reads, tier, True):
            env[main_direct.MAIN_DIRECT_ENV] = main_direct.env_value(
                agents, with_skill=main_direct.SKILL_TOOL in tools.names,
                mcp=tuple(name for name in tools.names if name.startswith("mcp__")),
            )
        return env
