"""PreToolUse guard: make the main call the planner subagent first.

Only where the pipeline set SCA_PLAN_AGENT (the plan comes from the "planner"
subagent, not from the nested claude call) and the request's plan is still
pending. The main session's Agent(subagent_type="planner") call is allowed and
its prompt is replaced by the request the nested planner would have read; any
other call is denied with the call to make. After MAX_DENIED_RESPONSES
responses with a denial the calls go through, so a turn that never calls the
planner is not stuck. A worker's calls (agent_id) are skipped.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit, plan_agent
    from slack_cli_agent.guard.pretool import plan_gate
    from slack_cli_agent.guard.pretool.delegation_guard import request_records
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, plan_agent
    from slack_cli_agent.guard.pretool import plan_gate
    from slack_cli_agent.guard.pretool.delegation_guard import request_records

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "plan_agent_gate"

#: Start of every denial reason; a denied call's tool_result carries it.
MARKER = "[계획 선호출]"
#: Responses with a denial in one request after which every call goes through.
MAX_DENIED_RESPONSES = 2
PLANNER_CALL = f'Agent(subagent_type="{plan_agent.PLANNER_NAME}", prompt="plan")'
REASON = (
    MARKER + " 이 요청의 계획을 먼저 받는다. 다른 도구를 부르기 전에, 다음 응답에 아래 호출 하나만 낸다.\n"
    f"  {PLANNER_CALL}\n계획이 돌아온 뒤 그 작업 순서에 따라 진행한다."
)
ESCAPE_NOTE = "계획 선호출 거부가 상한에 닿아 호출을 통과시킨다"


def _pending(data: dict[str, Any], env: Any) -> bool:
    if plan_gate.threshold_from_env(env) <= 0 or not plan_agent.agent_mode(env) or data.get("agent_id"):
        return False
    transcript = data.get("transcript_path")
    if not transcript:
        return False
    plan = plan_gate._read_plan(plan_gate.plan_path(transcript), time.time())
    return plan is not None and plan.get("status") == "pending"


def _rewrite(call: hookkit.Call) -> hookkit.GuardResult | None:
    found = plan_agent.planner_input(call.data["transcript_path"])
    if found is None:
        return None
    updated = {**call.tool_input, "prompt": found.prompt, "run_in_background": False}
    return hookkit.GuardResult(updated_input=updated)


def _denied_responses(call: hookkit.Call) -> int:
    responses = hookkit.responses_since_prompt(request_records(call.records()), MARKER)
    return sum(1 for response in responses if any(use.denied for use in response.uses))


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if not _pending(call.data, call.env):
        return None
    if plan_agent.is_planner_call(call.tool_name, call.tool_input):
        return _rewrite(call)
    if _denied_responses(call) >= MAX_DENIED_RESPONSES:
        hookkit._log(call, NAME, "escape", ESCAPE_NOTE)
        return None
    return hookkit.GuardResult(deny=REASON, rule_id="plan_first", match=f"tool={call.tool_name}")


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
