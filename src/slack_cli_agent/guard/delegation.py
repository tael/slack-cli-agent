"""Whether this turn's main can hand work to subagents, as the hooks read it."""

from __future__ import annotations

import os
from collections.abc import Mapping

#: Set by the pipeline when this turn's tool list has Agent or Task: the worker names, or "1".
AGENT_DELEGATION_ENV = "AGENT_DELEGATION"
AGENT_TOOLS = frozenset({"Agent", "Task"})


def delegation_from_env(env: Mapping[str, str] | None = None) -> bool:
    """AGENT_DELEGATION on: set and not "0". Absent or empty means off."""
    raw = (env if env is not None else os.environ).get(AGENT_DELEGATION_ENV, "")
    return str(raw).strip() not in ("", "0")
