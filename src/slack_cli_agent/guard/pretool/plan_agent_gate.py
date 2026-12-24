"""PreToolUse guard: the planner subagent comes before any worker.

Only on a turn with the plan flow on that can delegate (plan_agent.agent_mode). While the request's plan is
pending, the main session's first call decides: Agent(subagent_type="planner")
keeps the request the main wrote and is forced to the foreground;
any other non-Agent call marks the plan "skipped" (the main went on without
the planner) and goes through. A worker Agent/Task call before the planner,
pending or skipped, is denied with the call to make.
After MAX_DENIED_RESPONSES responses with a denial the calls go through, so a
turn that never calls the planner is not stuck. A late planner call after a
skip is still forced to the foreground. A worker's own calls (agent_id) are skipped.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit, lite, plan_agent, plan_prestart
    from slack_cli_agent.guard.delegation import AGENT_TOOLS
    from slack_cli_agent.guard.hookkit import request_records
    from slack_cli_agent.guard.posttool import plan_agent_result
    from slack_cli_agent.guard.pretool import plan_gate
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, lite, plan_agent, plan_prestart
    from slack_cli_agent.guard.delegation import AGENT_TOOLS
    from slack_cli_agent.guard.hookkit import request_records
    from slack_cli_agent.guard.posttool import plan_agent_result
    from slack_cli_agent.guard.pretool import plan_gate

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "plan_agent_gate"

#: Start of every denial reason; a denied call's tool_result carries it.
MARKER = "[계획 선호출]"
#: Responses with a denial in one request after which every call goes through.
MAX_DENIED_RESPONSES = 2
PLANNER_CALL = (
    f'Agent(subagent_type="{plan_agent.PLANNER_NAME}", description="{plan_agent.PLANNER_CALL_DESCRIPTION}", '
    'prompt="<사용자 요청 원문>")'
)
REASON = (
    MARKER + " 작업자에게 맡기기 전에 이 요청의 계획을 먼저 받는다. 다음 응답에 아래 호출 하나만 낸다.\n"
    f"  {PLANNER_CALL}\n계획이 돌아온 뒤 그 작업 순서에 따라 진행한다."
)
#: Start of the reason for a planner re-call after the one allowed retry.
RETRY_MARKER = "[계획 재호출 제한]"
RETRY_REASON = (
    RETRY_MARKER + " 계획을 두 번 받으려 했으나 받지 못했다. planner 를 다시 부르지 않는다. "
    "요청을 그대로 직접 처리한다."
)
#: Plan-file key set on the pending record a planner retry restores; the result hook carries it forward.
RETRY_KEY = "replanned"
RETRY_NOTE = "계획 재호출 한 번을 허용한다"
ESCAPE_NOTE = "계획 선호출 거부가 상한에 닿아 호출을 통과시킨다"


#: Plan statuses the planner call can still settle.
OPEN_STATUSES = ("pending", "skipped")
SKIPPED = "skipped"
#: Plan statuses that mean the planner call failed (plus every ``error:*``).
FAILED_STATUSES = ("bad_output", "bad_input")


def _plan(data: dict[str, Any], env: Any) -> dict[str, Any] | None:
    if not plan_agent.agent_mode(env) or data.get("agent_id"):
        return None
    transcript = data.get("transcript_path")
    if not transcript:
        return None
    return plan_gate._read_plan(plan_gate.plan_path(transcript), time.time())


def is_failed(status: Any) -> bool:
    """True for a plan the planner call left unusable."""
    return isinstance(status, str) and (status.startswith("error:") or status in FAILED_STATUSES)


def _retry(call: hookkit.Call, plan: dict[str, Any]) -> hookkit.GuardResult | None:
    """A planner re-call after a failed plan: the first goes back to pending, the next is denied."""
    if plan.get(RETRY_KEY):
        return hookkit.GuardResult(deny=RETRY_REASON, rule_id="plan_retry_cap", match=f"tool={call.tool_name}")
    record = {
        "status": "pending", "started_at": plan.get("started_at") or time.time(), RETRY_KEY: 1,
        **{key: plan[key] for key in plan_agent_result.NOTE_KEYS if key in plan},
    }
    plan_agent._plan_start()._write_json(plan_gate.plan_path(call.data["transcript_path"]), record)
    hookkit._log(call, NAME, "retry", RETRY_NOTE)
    return None


def _skip(transcript: str, plan: dict[str, Any]) -> None:
    """Settle the plan as skipped; the request files stay for a late planner call."""
    record = {"status": SKIPPED, "started_at": plan.get("started_at"), "finished_at": time.time()}
    if "lite_promoted" in plan:
        record["lite_promoted"] = plan["lite_promoted"]
    plan_agent._plan_start()._write_json(plan_gate.plan_path(transcript), record)


def _foreground(call: hookkit.Call) -> hookkit.GuardResult:
    """Forces the planner call to the foreground. With steps on, a step still
    waiting for approval goes after the request, as the nested call's prompt had it."""
    updated: dict[str, Any] = {**call.tool_input, "run_in_background": False}
    waiting = _waiting(call)
    prompt = updated.get("prompt")
    if plan_agent.prestart_enabled(call.env) and plan_agent.is_placeholder(prompt):
        stored = plan_agent.planner_input(str(call.data.get("transcript_path") or ""))
        if stored is not None:
            updated["prompt"] = prompt = stored.prompt
    if waiting and isinstance(prompt, str) and waiting not in prompt:
        updated["prompt"] = prompt.rstrip("\n") + "\n\n" + waiting
    return hookkit.GuardResult(updated_input=updated)


def _waiting(call: hookkit.Call) -> str:
    ps = plan_agent._plan_start()
    transcript = call.data.get("transcript_path")
    if not transcript or not ps.steps_enabled(dict(call.env)):
        return ""
    return str(ps._steps_module().waiting_section(ps.waiting_text(transcript)))


def _denied_responses(call: hookkit.Call) -> int:
    responses = hookkit.responses_since_prompt(request_records(call.records()), MARKER)
    return sum(1 for response in responses if any(use.denied for use in response.uses))


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    plan = _plan(call.data, call.env)
    if plan is not None and lite.path_open(plan, call.env) and lite.is_lite(plan):
        return None
    status = plan.get("status") if plan is not None else None
    if plan is not None and is_failed(status) and plan_agent.is_planner_call(call.tool_name, call.tool_input):
        denied = _retry(call, plan)
        if denied is not None:
            return denied
        plan, status = {**plan, "status": "pending"}, "pending"
    if plan is None or status not in OPEN_STATUSES:
        return None
    is_planner = plan_agent.is_planner_call(call.tool_name, call.tool_input)
    if (is_planner or call.tool_name in AGENT_TOOLS) and plan_agent.prestart_enabled(call.env):
        delivered = plan_prestart.deliver_at_gate(call, call.data["transcript_path"])
        if delivered is not None:
            return delivered
    if is_planner:
        return _foreground(call)
    if call.tool_name not in AGENT_TOOLS:
        if status == "pending":
            _skip(call.data["transcript_path"], plan)
        return None
    if _denied_responses(call) >= MAX_DENIED_RESPONSES:
        hookkit._log(call, NAME, "escape", ESCAPE_NOTE)
        if status == "pending":
            _skip(call.data["transcript_path"], plan)
        return None
    return hookkit.GuardResult(deny=REASON, rule_id="plan_first", match=f"tool={call.tool_name}")


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
