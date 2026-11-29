# Which tools one request may use. Three states rather than a list, because a
# list cannot tell "nobody named any tools" from "this turn must have none".

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from ..auth.tools import is_read_only_tool
from .capability import ToolRestriction


class ToolAccess(StrEnum):
    UNRESTRICTED = "unrestricted"
    ALLOWLIST = "allowlist"
    FORBIDDEN = "forbidden"


#: The subagent tool under its current and former name. The claude init event
#: lists it as Task when --tools names Agent.
SUBAGENT_TOOLS = frozenset({"Agent", "Task"})

_RESTRICTION: dict[ToolAccess, ToolRestriction] = {
    ToolAccess.UNRESTRICTED: ToolRestriction.NONE,
    ToolAccess.ALLOWLIST: ToolRestriction.EXACT_ALLOWLIST,
    ToolAccess.FORBIDDEN: ToolRestriction.ALL_FORBIDDEN,
}


@dataclass(frozen=True)
class ToolSelection:
    """What the caller asked for. What an engine holds is ToolRestriction."""

    access: ToolAccess = ToolAccess.UNRESTRICTED
    names: tuple[str, ...] = ()
    #: Names the tool policy vouches are lookups on this turn: the profile's
    #: readonly_tools on a non-owner or read-only turn. Left out of equality:
    #: it qualifies names, it is not another selection.
    lookups: frozenset[str] = field(default=frozenset(), compare=False)

    def __post_init__(self) -> None:
        # frozen keeps the value from changing; it does not keep a caller from
        # building a contradictory one through the constructor or
        # dataclasses.replace.
        if self.access is ToolAccess.ALLOWLIST and not self.names:
            raise ValueError(
                "허용할 도구 이름이 비어 있다. 도구를 쓰지 않으려면 forbid_all() 을 쓴다"
            )
        if self.access is not ToolAccess.ALLOWLIST and self.names:
            raise ValueError(f"{self.access} 상태에는 도구 이름을 둘 수 없다 : {self.names}")

    @classmethod
    def unrestricted(cls) -> ToolSelection:
        return cls()

    @classmethod
    def allow(cls, names: Sequence[str]) -> ToolSelection:
        return cls(access=ToolAccess.ALLOWLIST, names=tuple(names))

    @classmethod
    def from_names(cls, names: Sequence[str], *, lookups: Sequence[str] = ()) -> ToolSelection:
        """What a tool policy produced. No names is not a ban -- only a caller
        that means "this turn has no tools" says forbid_all()."""
        if not names:
            return cls.unrestricted()
        return cls(access=ToolAccess.ALLOWLIST, names=tuple(names), lookups=frozenset(lookups))

    @classmethod
    def forbid_all(cls) -> ToolSelection:
        return cls(access=ToolAccess.FORBIDDEN)

    @property
    def restriction(self) -> ToolRestriction:
        return _RESTRICTION[self.access]

    @property
    def can_act(self) -> bool:
        """Whether this turn may write/act, not just read.

        The engines gate an MCP server's per-turn write env on this
        (McpServerSpec.turn_env): a write-capable server stays closed on a
        turn that only reads, as defense-in-depth beside the claude-side
        tool allowlist.
        """
        if self.access is ToolAccess.FORBIDDEN:
            return False
        if self.access is ToolAccess.UNRESTRICTED:
            return True
        return any(not self.reads(name) for name in self.names)

    @property
    def can_delegate(self) -> bool:
        """Whether this turn can hand a branch to a profile subagent
        (Agent(subagent_type="lookup") and the like).

        Same test as engine/claude._agent_args, which decides whether --agents
        reaches the CLI. An unrestricted turn gets no --agents, so lookup and
        analyst do not exist there.
        """
        if self.access is not ToolAccess.ALLOWLIST:
            return False
        return any(name.split("(", 1)[0] in SUBAGENT_TOOLS for name in self.names)

    def reads(self, name: str) -> bool:
        """Whether one name in this selection only reads."""
        return is_read_only_tool(name) or name in self.lookups
