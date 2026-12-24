"""Single-loop turns: which lookups the main may run itself on a delegating turn.

The pipeline sets MAIN_DIRECT_ENV to the tools the turn's workers hold, so the
main never reaches past what a worker of the same turn could already call. The
engine's tool allowlist and every other PreToolUse guard still judge the call.
Writes stay with the workers.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

#: Comma list of tool names or patterns the turn's workers hold; absent keeps the main to workers only.
MAIN_DIRECT_ENV = "SCA_MAIN_DIRECT"

#: The owner and a turn the owner delegated. Matches TurnTier values.
TIERS = frozenset({"owner", "owner_trusted", "delegated"})

#: Loads the schemas of tools the turn already has; runs nothing.
SCHEMA_TOOL = "ToolSearch"
SKILL_TOOL = "Skill"

#: MCP servers whose few read tools a single-loop turn calls from its first response.
PRELOAD_SERVERS = frozenset({"slack_readonly"})


def applies(enabled: bool, tier: str, delegation: bool) -> bool:
    """One rule for the guard env and the prompt text, so neither contradicts the other."""
    return enabled and delegation and tier in TIERS


def env_value(agents: Mapping[str, Any], *, with_skill: bool, mcp: tuple[str, ...]) -> str:
    """MAIN_DIRECT_ENV for a turn whose workers are `agents`."""
    names: list[str] = []
    for definition in agents.values():
        # A definition without a tool list inherits the turn's.
        names += definition.cli_entry(with_skill=with_skill, mcp=mcp).get("tools", ["*"])
    return ",".join(dict.fromkeys(name.split("(", 1)[0] for name in names))


def preload_schemas(entries: Mapping[str, dict[str, Any]], env: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    """MCP entries whose PRELOAD_SERVERS skip ToolSearch deferral on a single-loop turn.

    alwaysLoad only moves the schemas into the first prompt; the allowlist and
    the guards still decide which tool runs.
    """
    load = PRELOAD_SERVERS if enabled(env) else frozenset()
    return {name: {**entry, "alwaysLoad": True} if name in load else entry for name, entry in entries.items()}


def enabled(env: Mapping[str, str] | None = None) -> bool:
    return bool(worker_tools(env if env is not None else os.environ))


def worker_tools(env: Mapping[str, str]) -> list[str]:
    return [name for name in str(env.get(MAIN_DIRECT_ENV, "")).split(",") if name.strip()]
