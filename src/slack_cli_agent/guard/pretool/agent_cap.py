"""PreToolUse guard: a turn must finish within the caps of its route.

A main-agent Agent call is denied once the request already spent a cap:
worker calls (the planner is not counted), elapsed time since the plan (or
the human message) started, tokens of the main, or tokens of its workers.
The reason tells the main to finish from the results it already has: on a
delegating turn the main-direct guard denies its own reads, so pointing it at
direct reads would only send it into a second denial. A call repeated after a
denial gets a shorter reason that names the cap as already reached.

The last slice of each token cap is a finishing reserve: once usage enters
it, new workers are denied with an instruction to write the final answer
now, so the answer is not cut by the hard cap mid-work.

Three tiers, picked per request: the single-change lite plan, the fast path
(a one-line concept question, see guard/query_route) and the deep path
(everything else, a loose hard cap).

Counts come from the transcript since the last human input; hook feedback
lines do not start a new request, so a rework after a Stop hook block keeps
the totals.

Runs inside guard/pretool/dispatch; ``<python> <this file>`` runs it alone.
Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit, lite, plan_agent, query_route
    from slack_cli_agent.guard.hookkit import Response
    from slack_cli_agent.guard.pretool.delegation_guard import request_records
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, lite, plan_agent, query_route
    from slack_cli_agent.guard.hookkit import Response
    from slack_cli_agent.guard.pretool.delegation_guard import request_records

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "agent_cap"

#: Start of every denial reason; a denied call's tool_result carries it.
MARKER = "[턴 상한]"

AGENT_TOOLS = frozenset({"Agent", "Task"})
NESTED_ENVS = ("SCA_VERIFY_NESTED",)



@dataclass(frozen=True)
class Caps:
    """Ceilings over one request; calls exclude the planner."""

    calls: int
    elapsed_sec: int
    main_tokens: int
    sub_tokens: int


CHANGE_CAPS = Caps(calls=3, elapsed_sec=90, main_tokens=200_000, sub_tokens=200_000)
FAST_CAPS = Caps(calls=2, elapsed_sec=45, main_tokens=100_000, sub_tokens=100_000)
DEEP_CAPS = Caps(calls=8, elapsed_sec=300, main_tokens=400_000, sub_tokens=600_000)

MAX_AGENT_CALLS = CHANGE_CAPS.calls
MAX_ELAPSED_SEC = CHANGE_CAPS.elapsed_sec
MAX_MAIN_TOKENS = CHANGE_CAPS.main_tokens
MAX_SUB_TOKENS = CHANGE_CAPS.sub_tokens

#: Share of a token cap held back for the final answer.
FINISH_RESERVE_RATIO = 0.2

_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")

CONTINUE_NOTE = "끝내지 못한 일은 답 끝에 [[CONTINUE]] 한 줄을 붙여 다음 턴으로 넘긴다."

REASON = (
    MARKER + " 이번 요청은 {cap} 상한({detail})을 넘어서 작업자를 새로 시작하지 않는다. "
    "지금까지 받은 결과로 마무리하고 답한다. " + CONTINUE_NOTE
)

#: A worker call the same request already had denied by this guard.
REPEAT_REASON = (
    MARKER + " {cap} 상한이 이미 찼고 작업자 호출은 같은 이유로 거부된다. "
    "다시 호출하지 말고 지금까지 받은 결과로 최종 답을 바로 쓴다. 확인하지 못한 부분은 답에 미확인으로 적는다."
)

FINISH_REASON = (
    MARKER + " 이번 요청은 {cap}이 마무리 예약 구간({detail})에 들어서 작업자를 새로 시작하지 않는다. "
    "더 조사하지 말고 지금까지 받은 결과만으로 최종 답을 바로 쓴다. "
    "확인하지 못한 부분은 답에 미확인으로 적는다."
)


def finish_reserve(cap: int) -> int:
    """Tokens of ``cap`` kept for writing the final answer."""
    return int(cap * FINISH_RESERVE_RATIO)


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


def request_started(plan: Mapping[str, Any] | None, records: Sequence[Mapping[str, Any]]) -> float | None:
    """Plan start, else the timestamp of the last human input."""
    if plan is not None and (started := plan_started(plan)) is not None:
        return started
    for record in reversed(records):
        if record.get("type") == "user" and hookkit.is_human_input(record):
            stamp = record.get("timestamp")
            if not isinstance(stamp, str):
                return None
            try:
                return datetime.fromisoformat(stamp).timestamp()
            except ValueError:
                return None
    return None


def pick_caps(plan: Mapping[str, Any] | None, records: Sequence[Mapping[str, Any]]) -> Caps:
    """Change plan first, then the fast path for a concept question, else deep."""
    if capped_plan(plan):
        return CHANGE_CAPS
    if query_route.classify(query_route.request_text(records)) == query_route.FAST:
        return FAST_CAPS
    return DEEP_CAPS


def exceeded(
    plan: Mapping[str, Any] | None, records: Sequence[Mapping[str, Any]], tool_use_id: str | None, now: float,
    caps: Caps | None = None,
) -> tuple[str, str, bool] | None:
    """(cap name, detail, in finishing reserve) of the first cap the request
    is over or has entered the reserve of, or None. Hard caps win."""
    caps = caps or pick_caps(plan, records)
    window = request_window(records)
    calls = agent_calls_before(hookkit.responses_since_prompt(records, MARKER), tool_use_id)
    if calls >= caps.calls:
        return "작업자 호출", f"{calls}회 호출, 상한 {caps.calls}회", False
    started = request_started(plan, records)
    if started is not None and now - started > caps.elapsed_sec:
        return "경과 시간", f"{int(now - started)}초 경과, 상한 {caps.elapsed_sec}초", False
    main = main_tokens(window)
    if main > caps.main_tokens:
        return "메인 토큰", f"{main}토큰 사용, 상한 {caps.main_tokens}", False
    sub = sub_tokens(window)
    if sub > caps.sub_tokens:
        return "작업자 토큰", f"{sub}토큰 사용, 상한 {caps.sub_tokens}", False
    if main > caps.main_tokens - finish_reserve(caps.main_tokens):
        return "메인 토큰", f"{main}토큰 사용, 상한 {caps.main_tokens}", True
    if sub > caps.sub_tokens - finish_reserve(caps.sub_tokens):
        return "작업자 토큰", f"{sub}토큰 사용, 상한 {caps.sub_tokens}", True
    return None


def reached(call: hookkit.Call) -> tuple[str, str, bool, bool] | None:
    """(cap name, detail, in finishing reserve, a worker call already denied)
    when the main's request has reached a cap, whatever tool ``call`` is."""
    if call.data.get("agent_id") or any(call.env.get(name) for name in NESTED_ENVS):
        return None
    transcript = call.data.get("transcript_path")
    if not transcript:
        return None
    plan = _read_plan(str(transcript))
    records = request_records(call.records())
    tool_use_id = call.data.get("tool_use_id")
    found = exceeded(plan, records, tool_use_id, time.time())
    if found is None:
        return None
    responses = hookkit.responses_since_prompt(records, MARKER)
    repeated = any(use.denied and use.name in AGENT_TOOLS for response in responses for use in response.uses)
    return (*found, repeated)


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name not in AGENT_TOOLS or plan_agent.is_planner_call(call.tool_name, call.tool_input):
        return None
    found = reached(call)
    if found is None:
        return None
    cap, detail, in_reserve, repeated = found
    template = REPEAT_REASON if repeated else FINISH_REASON if in_reserve else REASON
    reason = template.format(cap=cap, detail=detail)
    return hookkit.GuardResult(deny=reason, rule_id="agent_cap", match=cap)


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
