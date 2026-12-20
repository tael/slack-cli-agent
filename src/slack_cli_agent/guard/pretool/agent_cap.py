"""PreToolUse guard: a turn on the single-change path must finish without new workers.

On a turn whose plan is an unpromoted lite plan carrying a ``change`` field,
a main-agent Agent call is denied once the request already spent a cap:
worker calls (the planner is not counted), elapsed time since the plan
started, tokens of the main, or tokens of its workers. The reason tells the
main to finish with direct reads.

Counts come from the transcript since the last human input; hook feedback
lines do not start a new request, so a rework after a Stop hook block keeps
the totals. A turn without a ``change`` plan is never touched.

Runs inside guard/pretool/dispatch; ``<python> <this file>`` runs it alone.
Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit, lite, plan_agent
    from slack_cli_agent.guard.hookkit import Response
    from slack_cli_agent.guard.pretool.delegation_guard import request_records
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, lite, plan_agent
    from slack_cli_agent.guard.hookkit import Response
    from slack_cli_agent.guard.pretool.delegation_guard import request_records

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "agent_cap"

#: Start of every denial reason; a denied call's tool_result carries it.
MARKER = "[턴 상한]"

AGENT_TOOLS = frozenset({"Agent", "Task"})
NESTED_ENVS = ("SCA_VERIFY_NESTED",)

#: Worker calls allowed in one request, the planner excluded.
MAX_AGENT_CALLS = 3
#: Seconds since the plan started after which no new worker starts.
MAX_ELAPSED_SEC = 90
#: Token ceilings, each over one request.
MAX_MAIN_TOKENS = 200_000
MAX_SUB_TOKENS = 200_000

_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")

REASON = (
    MARKER + " 이번 요청은 {cap} 상한({detail})을 넘어서 작업자를 새로 시작하지 않는다. "
    "지금까지 받은 결과와 직접 조회(Read, Grep, Bash)로 마무리하고 답한다. "
    "끝내지 못한 일은 답 끝에 [[CONTINUE]] 한 줄을 붙여 다음 턴으로 넘긴다."
)


def capped_plan(plan: Mapping[str, Any] | None) -> bool:
    """True when the plan is an unpromoted lite plan with a ``change`` field."""
    return lite.is_lite(plan) and bool(plan and plan.get("change"))


def _read_plan(transcript: str) -> dict[str, Any] | None:
    try:
        plan = json.loads(lite.plan_file(transcript).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return plan if isinstance(plan, dict) else None


def plan_started(plan: Mapping[str, Any]) -> float | None:
    """When the request's plan began. A settled plan record drops
    ``started_at``, so it falls back to the finish time minus the planner's
    elapsed seconds, then to the finish time."""
    started = plan.get("started_at")
    if isinstance(started, (int, float)):
        return float(started)
    finished = plan.get("finished_at")
    if not isinstance(finished, (int, float)):
        return None
    elapsed = plan.get("elapsed_sec")
    return float(finished) - (float(elapsed) if isinstance(elapsed, (int, float)) and elapsed > 0 else 0.0)


def _number(value: object) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _usage_total(usage: object) -> int:
    if not isinstance(usage, Mapping):
        return 0
    return sum(_number(usage.get(key)) for key in _USAGE_KEYS)


def request_window(records: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The records after the last human input."""
    start = 0
    for index, record in enumerate(records):
        if record.get("type") == "user" and hookkit.is_human_input(record):
            start = index + 1
    return list(records[start:])


def main_tokens(window: Sequence[Mapping[str, Any]]) -> int:
    """Token total of the main's responses; one response is one message id,
    and its largest usage line wins because a streamed message repeats it."""
    best: dict[str, int] = {}
    for record in window:
        message = record.get("message")
        if record.get("type") != "assistant" or not isinstance(message, Mapping):
            continue
        key = str(message.get("id") or record.get("uuid") or len(best))
        best[key] = max(best.get(key, 0), _usage_total(message.get("usage")))
    return sum(best.values())


def sub_tokens(window: Sequence[Mapping[str, Any]]) -> int:
    """Token total of the workers whose result is on record."""
    total = 0
    for record in window:
        result = record.get("toolUseResult")
        if not isinstance(result, Mapping) or "agentId" not in result:
            continue
        total += _number(result.get("totalTokens")) or _usage_total(result.get("usage"))
    return total


def agent_calls_before(responses: Sequence[Response], tool_use_id: str | None) -> int:
    """Worker calls the main made earlier in the request, the planner and
    the calls any guard denied excluded. Without a match for ``tool_use_id``
    every response counts as earlier."""
    count = 0
    for response in responses:
        ids = [use.tool_use_id for use in response.uses]
        uses = response.uses[:ids.index(tool_use_id)] if tool_use_id and tool_use_id in ids else response.uses
        count += sum(
            1 for use in uses
            if use.name in AGENT_TOOLS and not use.denied and not plan_agent.is_planner_call(use.name, use.tool_input)
            and not (use.result and hookkit.is_hook_denied(use.result))
        )
        if uses is not response.uses:
            break
    return count


def exceeded(
    plan: Mapping[str, Any], records: Sequence[Mapping[str, Any]], tool_use_id: str | None, now: float,
) -> tuple[str, str] | None:
    """(cap name, detail) of the first cap the request is over, or None."""
    window = request_window(records)
    calls = agent_calls_before(hookkit.responses_since_prompt(records, MARKER), tool_use_id)
    if calls >= MAX_AGENT_CALLS:
        return "작업자 호출", f"{calls}회 호출, 상한 {MAX_AGENT_CALLS}회"
    started = plan_started(plan)
    if started is not None and now - started > MAX_ELAPSED_SEC:
        return "경과 시간", f"{int(now - started)}초 경과, 상한 {MAX_ELAPSED_SEC}초"
    main = main_tokens(window)
    if main > MAX_MAIN_TOKENS:
        return "메인 토큰", f"{main}토큰 사용, 상한 {MAX_MAIN_TOKENS}"
    sub = sub_tokens(window)
    if sub > MAX_SUB_TOKENS:
        return "작업자 토큰", f"{sub}토큰 사용, 상한 {MAX_SUB_TOKENS}"
    return None


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name not in AGENT_TOOLS or call.data.get("agent_id"):
        return None
    if any(call.env.get(name) for name in NESTED_ENVS):
        return None
    if plan_agent.is_planner_call(call.tool_name, call.tool_input):
        return None
    transcript = call.data.get("transcript_path")
    if not transcript:
        return None
    plan = _read_plan(str(transcript))
    if not capped_plan(plan) or plan is None:
        return None
    records = request_records(call.records())
    found = exceeded(plan, records, call.data.get("tool_use_id"), time.time())
    if found is None:
        return None
    cap, detail = found
    return hookkit.GuardResult(deny=REASON.format(cap=cap, detail=detail), rule_id="agent_cap", match=cap)


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
