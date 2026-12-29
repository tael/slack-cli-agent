"""Small per-turn decisions the request pipeline shares."""

from __future__ import annotations

from ..auth.principal import Principal, TrustLevel
from ..engine.base import Engine, EngineResponse
from ..engine.runner import FallbackEngine
from ..engine.tool_selection import ToolSelection
from .channel_kind import is_direct_message_channel


def can_delegate(engine: Engine, tools: ToolSelection) -> bool:
    """Tool list has Agent or Task and the engine has subagents: the two
    conditions engine/claude._agent_args uses to send --agents."""
    return tools.can_delegate and engine.has_subagents()


def is_owner_dm_turn(principal: Principal, channel: str) -> bool:
    return principal.trust is TrustLevel.OWNER and is_direct_message_channel(channel)


def turn_runs_interactive(engine: object, principal: Principal, channel: str) -> bool:
    """Whether this turn will run on the interactive transport, before its request exists."""
    return isinstance(engine, Engine) and engine.runs_interactive(is_owner_dm_turn(principal, channel))


def legacy_session_names(engine: object) -> tuple[str, ...]:
    """Engine names older session rows hold for the engine serving this turn.

    Rows were once keyed on the delegating engine's own name. Before an
    approved switch those rows are the primary's sessions; after it the
    serving engine is the secondary, and none of them may be handed to it.
    """
    if isinstance(engine, FallbackEngine) and engine.serving_name() == engine.primary.name:
        return (engine.name,)
    return ()


def switched_to_secondary(engine: object, session_engine: str, answering: str) -> bool:
    """Whether the fallback engine answered a request composed for another engine's session."""
    return (
        isinstance(engine, FallbackEngine)
        and answering == engine.secondary.name and session_engine not in ("", answering)
    )


INTERACTIVE_FINGERPRINT_SUFFIX = "|interactive"


def session_fingerprint(fingerprint: str, interactive: bool) -> str:
    """The session fingerprint with the execution mode folded in.

    A claude session keeps the tool schema of the turn that opened it, so a
    session opened on `-p` has an Agent tool without the teammate `name`
    parameter even when a later interactive turn resumes it with agent teams
    on. Marking interactive turns makes the first one open a new session. An
    empty fingerprint stays empty: it means "do not compare".
    """
    return fingerprint + INTERACTIVE_FINGERPRINT_SUFFIX if fingerprint and interactive else fingerprint


def turn_token_warning(response: EngineResponse, warn_at: int) -> str:
    """Logged rather than blocking the answer: cutting the turn at a limit
    would lose its answer.
    """
    usage = response.usage
    if warn_at <= 0 or usage is None:
        return ""
    total = (
        int(usage.input_tokens or 0)
        + int(usage.cache_read_tokens or 0)
        + int(usage.cache_creation_tokens or 0)
        + int(usage.output_tokens or 0)
    )
    if total < warn_at:
        return ""
    calls = response.turns if isinstance(response.turns, int) and response.turns > 0 else 1
    return f"턴 토큰 {total} 이 임계 {warn_at} 을 넘었다 (엔진 호출 {calls}회)"
