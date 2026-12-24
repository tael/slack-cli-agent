"""PreToolUse guard: a single-change turn gets one handoff worker, nothing else.

On an unpromoted lite plan with a ``change`` target the cheapest measured path is
one handoff (or coder) call that reads, edits and re-reads the target, then the
main's own loader-parse line. This guard lets that one call through when its
brief names the target, and denies every other worker call (analyst, verifier,
probe, a second handoff) with the exact next calls. Denied calls do not count as
the one worker. A denial never promotes the plan: the main can still edit the
target itself. The planner's own call is never touched.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit, lite_change, plan_agent
    from slack_cli_agent.guard.delegation import AGENT_TOOLS
    from slack_cli_agent.guard.hookkit import request_records
    from slack_cli_agent.guard.pretool import lite_counter
    from slack_cli_agent.guard.pretool.agent_cap import agent_calls_before
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, lite_change, plan_agent
    from slack_cli_agent.guard.delegation import AGENT_TOOLS
    from slack_cli_agent.guard.hookkit import request_records
    from slack_cli_agent.guard.pretool import lite_counter
    from slack_cli_agent.guard.pretool.agent_cap import agent_calls_before

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "plan_scope_guard"


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name not in AGENT_TOOLS or plan_agent.is_planner_call(call.tool_name, call.tool_input):
        return None
    target = lite_counter.change_target(call)
    if target is None:
        return None
    responses = hookkit.responses_since_prompt(request_records(call.records()))
    so_far = agent_calls_before(responses, call.data.get("tool_use_id"))
    reason = lite_change.scope_reason(
        call.tool_input.get("subagent_type"), call.tool_input.get("prompt"), target, so_far,
    )
    if not reason:
        return None
    return hookkit.GuardResult(deny=reason, rule_id="plan_scope", match=call.tool_name)


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
