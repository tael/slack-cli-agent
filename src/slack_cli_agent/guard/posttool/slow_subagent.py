"""PostToolUse hook: leave a warning record when one subagent call runs long.

Claude Code reports ``totalDurationMs`` on the Agent/Task result. A call over
SLOW_SUBAGENT_SEC is appended to ``slow-subagent.jsonl`` under the hook state directory so
long delegation chains can be counted afterwards. It adds nothing to the
context and never blocks.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()

#: A subagent call strictly longer than this many seconds is recorded.
SLOW_SUBAGENT_SEC = 120.0
SLOW_LOG_FILE = "slow-subagent.jsonl"
AGENT_TOOLS = frozenset({"Agent", "Task"})


def duration_sec(response: Any) -> float | None:
    """Seconds the subagent ran, from the result's ``totalDurationMs``."""
    if not isinstance(response, Mapping):
        return None
    millis = response.get("totalDurationMs")
    if isinstance(millis, bool) or not isinstance(millis, (int, float)):
        return None
    return float(millis) / 1000


def warning_text(seconds: float) -> str:
    return f"서브에이전트 1회가 {seconds:.0f}초 걸렸다(상한 {SLOW_SUBAGENT_SEC:.0f}초 초과)"


def handle(
    data: Mapping[str, Any],
    env: Mapping[str, str] | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any] | None:
    """The record written for a slow subagent call, None when nothing was due."""
    if data.get("tool_name") not in AGENT_TOOLS:
        return None
    response = data.get("tool_response")
    seconds = duration_sec(response)
    if seconds is None or seconds <= SLOW_SUBAGENT_SEC:
        return None
    environ = env if env is not None else os.environ
    raw_dir = environ.get(hookkit.STATE_DIR_ENV)
    tool_input = data.get("tool_input")
    agent_type = tool_input.get("subagent_type") if isinstance(tool_input, Mapping) else None
    record = {
        "time": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(clock())),
        "session": data.get("session_id"),
        "agent_type": agent_type or (response.get("agentType") if isinstance(response, Mapping) else None),
        "duration_sec": round(seconds, 1),
        "limit_sec": SLOW_SUBAGENT_SEC,
        "warning": warning_text(seconds),
    }
    hookkit.append_jsonl(Path(raw_dir) / SLOW_LOG_FILE if raw_dir else None, record)
    return record


def main() -> int:
    with contextlib.suppress(Exception):
        data = json.load(sys.stdin)
        if isinstance(data, dict):
            handle(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
