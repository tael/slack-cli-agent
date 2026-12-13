"""PreToolUse guard: keep a delegating turn's planned lookups with the workers.

plan_gate injects the planner's branches with a worker named on each, but
the main often runs those lookups itself anyway: it had already picked its
tools before the plan arrived, or it took over a branch whose worker came
back short and ran a long chain of direct calls. Either way the branches
run one by one in the main instead of side by side in workers.

On a turn where the engine set both PLAN_GATE and AGENT_DELEGATION, and the
request's plan names a worker on at least one branch, a direct external
lookup (an MCP read, WebSearch, WebFetch) by the main is judged like this
within the current request:

- no Agent call yet: denied, with the Agent calls to make for the plan's
  independent delegated branches;
- after the first Agent call: up to ``VERIFY_BUDGET`` direct lookups are
  allowed (spot-checking a worker's figure against its source). The next one
  is denied with a reason telling the main to hand what is left to a worker.

Escape hatch: after ``MAX_DENIALS`` responses with a denial in one request
every call goes through, so a turn the plan does not fit cannot be stuck.
Hook feedback lines (Stop hook feedback) do not start a new request.

Local reads (Read, Grep, Glob, Bash) are never judged here; main_direct_guard
runs first and denies every non-Agent call of the main on a delegating turn. A worker's own
calls (hook input carries agent_id) are skipped.

Never fails the tool call -- every path ends in exit 0. A denial is
communicated through the PreToolUse JSON on stdout.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit, plan_agent
    from slack_cli_agent.guard.hookkit import Response, Use
    from slack_cli_agent.guard.posttool.parallel_nudge import is_read
    from slack_cli_agent.guard.pretool import plan_gate
    from slack_cli_agent.guard.pretool.serial_read_guard import responses_since_prompt
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, plan_agent
    from slack_cli_agent.guard.hookkit import Response, Use
    from slack_cli_agent.guard.posttool.parallel_nudge import is_read
    from slack_cli_agent.guard.pretool import plan_gate
    from slack_cli_agent.guard.pretool.serial_read_guard import responses_since_prompt

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "delegation_guard"

#: Start of every denial reason; a denied call's tool_result carries it.
MARKER = "[위임 갈래]"

#: Per-bot off switch: "0" disables the guard (other values or absent: on).
GUARD_ENV = "SCA_DELEGATION_GUARD"

#: Direct lookups allowed after the first Agent call.
VERIFY_BUDGET = 2
#: Responses with a denial in one request after which every call goes through.
MAX_DENIALS = 2

AGENT_TOOLS = frozenset({"Agent", "Task"})
WEB_TOOLS = frozenset({"WebSearch", "WebFetch"})

REASON_FIRST = (
    MARKER + " 이번 요청의 작업 순서는 아래 갈래를 작업자에게 맡긴다. 이 조회를 직접 하지 말고 "
    "아래 Agent 호출을 다음 응답 하나에 함께 낸다. 지시문에는 범위, 목표, 금지 조건, 반환 형식, "
    "종료 기한을 적는다.\n"
)
REASON_BUDGET = (
    MARKER + " 작업자 결과를 받은 뒤 직접 조회를 {budget}번 했다. 더 조회할 것이 남았으면 그 부분만 "
    "Agent 로 다시 맡긴다. 작업자 결과가 부족했던 갈래는 무엇이 부족했는지와 쓸 도구를 지시문에 적는다. "
    "의존이 없는 갈래는 한 응답에 함께 부른다."
)


def is_direct_lookup(name: str, tool_input: dict[str, Any]) -> bool:
    """An external read the plan's workers could make instead of the main."""
    if name in WEB_TOOLS:
        return True
    return name.startswith("mcp__") and is_read(name, tool_input)


def delegated_branches(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        b for b in plan.get("branches") or []
        if isinstance(b, dict) and (b.get("delegate") or "none") != "none"
    ]


def _split(responses: list[Response], tool_use_id: str | None) -> tuple[list[Response], list[Use]]:
    """(earlier responses, uses of the current response before this call).
    Without a match every response counts as earlier."""
    for index, response in enumerate(responses):
        ids = [u.tool_use_id for u in response.uses]
        if tool_use_id and tool_use_id in ids:
            return responses[:index], response.uses[:ids.index(tool_use_id)]
    return responses, []


def request_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drops the user lines Claude Code writes for hook feedback (isMeta,
    such as "Stop hook feedback:"). They are not a new request, and taking
    them for one would forget the Agent calls the main already made."""
    return [r for r in records if not (r.get("type") == "user" and r.get("isMeta"))]


def judge(
    responses: list[Response],
    tool_use_id: str | None,
    name: str,
    tool_input: dict[str, Any],
    plan: dict[str, Any] | None,
    budget: int = VERIFY_BUDGET,
    max_denials: int = MAX_DENIALS,
) -> str:
    """One of ``not_lookup``, ``no_plan``, ``exhausted``, ``deny_first``,
    ``deny_budget``, ``verify``. Pure over the parsed transcript."""
    if not is_direct_lookup(name, tool_input):
        return "not_lookup"
    if (
        plan is None or plan.get("status") != "ok" or plan.get("type") == "short"
        or not delegated_branches(plan)
    ):
        return "no_plan"
    earlier, siblings = _split(responses, tool_use_id)
    # A denied batch counts once: its calls are denied together.
    if sum(1 for r in earlier if any(u.denied for u in r.uses)) >= max_denials:
        return "exhausted"
    before = [u for r in earlier for u in r.uses] + siblings
    first_agent = next(
        (
            i for i, u in enumerate(before)
            if u.name in AGENT_TOOLS and not u.denied and not plan_agent.is_planner_call(u.name, u.tool_input)
        ),
        None,
    )
    if first_agent is None:
        return "deny_first"
    direct = sum(
        1 for u in before[first_agent + 1:]
        if not u.denied and is_direct_lookup(u.name, u.tool_input)
    )
    return "deny_budget" if direct >= budget else "verify"


def first_calls(plan: dict[str, Any]) -> list[str]:
    """Agent calls for the delegated branches to start now."""
    calls = plan_gate._parallel_calls(plan)
    if calls:
        return calls
    branch = delegated_branches(plan)[0]
    skills = plan_gate.skill_names()
    brief = plan_gate.delegation_brief(branch, skills)
    call = f'  Agent(subagent_type="{plan_gate.branch_delegate(branch, skills)}", prompt="{brief}")'
    return [call]


def build_reason(verdict: str, plan: dict[str, Any], budget: int = VERIFY_BUDGET) -> str:
    if verdict == "deny_first":
        return REASON_FIRST + "\n".join(first_calls(plan))
    return REASON_BUDGET.format(budget=budget)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def decide(
    data: dict[str, Any], sleep: Any = time.sleep, clock: Any = time.time, call: hookkit.Call | None = None,
) -> tuple[str, dict[str, Any] | None]:
    call = call if call is not None else hookkit.Call(data)
    # SCA_DELEGATION_GUARD=0 turns this guard off for one bot without touching
    # PLAN_GATE: the plan injection stays.
    if os.environ.get(GUARD_ENV, "").strip() == "0":
        return "off", None
    if plan_gate.threshold_from_env() <= 0 or not plan_gate.delegation_from_env():
        return "off", None
    if data.get("agent_id"):
        return "subagent", None
    name = str(data.get("tool_name") or "")
    tool_input = data.get("tool_input") or {}
    if not is_direct_lookup(name, tool_input):
        return "not_lookup", None
    transcript = data.get("transcript_path")
    if not transcript or not os.path.exists(transcript):
        return "no_transcript", None
    path = plan_gate.plan_path(transcript)
    plan = plan_gate._read_plan(path, clock())
    waits = not plan_agent.agent_mode() and not plan_gate.injected_path(transcript).exists()
    if plan is not None and plan.get("status") == "pending" and waits:
        plan = plan_gate._wait_plan(path, plan, sleep, clock, call)
    budget = _env_int("DELEGATION_GUARD_BUDGET", VERIFY_BUDGET)
    responses = responses_since_prompt(request_records(call.records()), MARKER)
    verdict = judge(responses, data.get("tool_use_id"), name, tool_input, plan, budget)
    return verdict, plan


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    verdict, plan = decide(call.data, call=call)
    if verdict not in ("deny_first", "deny_budget") or plan is None:
        return None
    budget = _env_int("DELEGATION_GUARD_BUDGET", VERIFY_BUDGET)
    return hookkit.GuardResult(deny=build_reason(verdict, plan, budget))


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
