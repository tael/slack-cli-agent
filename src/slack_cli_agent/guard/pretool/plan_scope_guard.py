"""PreToolUse guard: a single-change turn does not call workers.

On an unpromoted lite plan with a ``change`` target the main edits the file
itself. The first worker call is denied with that instruction. lite_counter has
already counted it; the second worker call promotes the plan to branch, so this
guard no longer sees a lite plan and the call goes on through the normal path.
The planner's own call is never touched.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit, lite_change, plan_agent
    from slack_cli_agent.guard.pretool import lite_counter
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, lite_change, plan_agent
    from slack_cli_agent.guard.pretool import lite_counter

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "plan_scope_guard"


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name not in plan_agent.AGENT_TOOLS or plan_agent.is_planner_call(call.tool_name, call.tool_input):
        return None
    if lite_counter.change_target(call) is None:
        return None
    return hookkit.GuardResult(deny=lite_change.SCOPE_REASON, rule_id="plan_scope", match=call.tool_name)


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
