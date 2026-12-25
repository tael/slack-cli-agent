"""PostToolUse and PostToolUseFailure hook: count 429s and timeouts per tool or host.

Claude Code runs PostToolUse only for a call that succeeded and
PostToolUseFailure for one that failed, so this script is registered for both.
It adds nothing to the context. State and rules are in guard/tool_circuit.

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
    from slack_cli_agent.guard import tool_circuit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import tool_circuit

HOOK_SCRIPT = Path(__file__).resolve()
FAILURE_EVENT = "PostToolUseFailure"


def handle(
    data: Mapping[str, Any],
    env: Mapping[str, str] | None = None,
    clock: Callable[[], float] = time.time,
) -> None:
    tool_name = str(data.get("tool_name") or "")
    tool_input = data.get("tool_input")
    key = tool_circuit.target(tool_name, tool_input if isinstance(tool_input, Mapping) else {})
    breaker = tool_circuit.breaker(env if env is not None else os.environ, clock)
    if key is None or breaker is None:
        return
    if data.get("hook_event_name") == FAILURE_EVENT:
        # A cancelled call says nothing about the far side.
        if data.get("is_interrupt"):
            return
        failure = tool_circuit.classify(tool_name, str(data.get("error") or ""), clock())
    else:
        failure = tool_circuit.classify_output(tool_name, data.get("tool_response"), clock())
    # Any other outcome means the far side answered.
    if failure is None:
        breaker.success(key)
    else:
        breaker.failure(key, failure)


def main() -> int:
    with contextlib.suppress(Exception):
        data = json.load(sys.stdin)
        if isinstance(data, dict):
            handle(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
