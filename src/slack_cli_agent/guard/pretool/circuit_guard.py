"""PreToolUse guard: refuse a tool or host that is cooling down after 429s or timeouts.

The refusal comes at once, so the call waits neither for the tool's own retry
sleeps nor for its timeout. State and rules are in guard/tool_circuit.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard import tool_circuit

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "circuit_guard"


def check(call: hookkit.Call, clock: Callable[[], float] = time.time) -> hookkit.GuardResult | None:
    key = tool_circuit.target(call.tool_name, call.tool_input)
    breaker = tool_circuit.breaker(call.env, clock)
    if key is None or breaker is None:
        return None
    reason = breaker.admit(key)
    return None if reason is None else hookkit.GuardResult(deny=reason, rule_id="cooling_down", match=key)


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
