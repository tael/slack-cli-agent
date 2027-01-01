"""PreToolUse guard: a turn must finish within the caps of its route.

A main-agent Agent call is denied once the request already spent a cap:
worker calls, elapsed time since the human message, tokens of the main, or tokens of its workers.
The reason tells the main to finish from the results it already has: on a
delegating turn the main-direct guard denies its own calls, so pointing it at
direct reads would only send it into a second denial. A call repeated after a
denial gets a shorter reason that names the cap as already reached.

The last slice of each token cap is a finishing reserve: once usage enters
it, new workers are denied with an instruction to write the final answer
now, so the answer is not cut by the hard cap mid-work. The time cap has no
such reserve for direct calls, but a worker started in its last slice returns
after it, so only a new foreground worker is denied there. Time the machine
slept during the turn does not count toward the time cap.

Two tiers, picked per request: the fast path (a one-line concept question,
see guard/query_route) and the deep path (everything else, a loose hard cap).

Counts come from the transcript since the last human input; hook feedback
lines do not start a new request, so a rework after a Stop hook block keeps
the totals.

Runs inside guard/pretool/dispatch; ``<python> <this file>`` runs it alone.
Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import math
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit, query_route
    from slack_cli_agent.guard.delegation import AGENT_TOOLS
    from slack_cli_agent.guard.hookkit import Response, request_records
    from slack_cli_agent.guard.pretool import turn_budget
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, query_route
    from slack_cli_agent.guard.delegation import AGENT_TOOLS
    from slack_cli_agent.guard.hookkit import Response, request_records
    from slack_cli_agent.guard.pretool import turn_budget

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "agent_cap"

#: Start of every denial reason; a denied call's tool_result carries it.
MARKER = "[턴 상한]"

#: Cap name of the time cap, as ``exceeded`` returns it.
ELAPSED_CAP = "경과 시간"

NESTED_ENVS = ("SCA_VERIFY_NESTED",)



@dataclass(frozen=True)
class Caps:
    """Ceilings over one request."""

    calls: int
    elapsed_sec: int
    main_tokens: int
    sub_tokens: int


FAST_CAPS = Caps(calls=2, elapsed_sec=45, main_tokens=100_000, sub_tokens=100_000)
DEEP_CAPS = Caps(calls=8, elapsed_sec=300, main_tokens=400_000, sub_tokens=600_000)

#: Share of a token or time cap held back for the final answer.
FINISH_RESERVE_RATIO = 0.2

_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens")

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


CLOSING_REASON = (
    MARKER + " 이번 요청은 경과 시간 상한 {cap}초까지 {left}초 남아서 작업자를 새로 시작하지 않는다. "
    "작업자는 그 안에 돌아오지 못한다. 지금까지 확보한 근거로 답을 쓰고, 확인하지 못한 부분은 답에 미확인으로 적는다. "
    + CONTINUE_NOTE
)


def finish_reserve(cap: int) -> int:
    """The part of ``cap`` kept for writing the final answer."""
    return int(cap * FINISH_RESERVE_RATIO)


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
        total += _usage_total(result.get("usage")) or _number(result.get("totalTokens"))
    return total


def agent_calls_before(responses: Sequence[Response], tool_use_id: str | None) -> int:
    """Worker calls the main made earlier in the request, without the calls
    any guard denied. Without a match for ``tool_use_id``
    every response counts as earlier."""
    count = 0
    for response in responses:
        ids = [use.tool_use_id for use in response.uses]
        uses = response.uses[:ids.index(tool_use_id)] if tool_use_id and tool_use_id in ids else response.uses
        count += sum(
            1 for use in uses
            if use.name in AGENT_TOOLS and not use.denied
            and not (use.result and hookkit.is_hook_denied(use.result))
        )
        if uses is not response.uses:
            break
    return count


def _stamp(record: Mapping[str, Any]) -> float | None:
    stamp = record.get("timestamp")
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return None


def request_started(records: Sequence[Mapping[str, Any]]) -> float | None:
    """The timestamp of the last human input."""
    for record in reversed(records):
        if record.get("type") == "user" and hookkit.is_human_input(record):
            return _stamp(record)
    return None


def _writing_started(records: Sequence[Mapping[str, Any]], tool_use_id: str | None) -> float | None:
    """When the model began writing the call: the last prompt or tool result
    on record before it. Hook feedback lines count here."""
    began = None
    for record in records:
        if record.get("type") == "user":
            began = _stamp(record)
            continue
        content = hookkit.message_content(record)
        if tool_use_id and isinstance(content, list) and any(
            isinstance(block, Mapping) and block.get("id") == tool_use_id for block in content
        ):
            break
    return began


def _awake_now(env: Mapping[str, str]) -> float:
    """The wall clock without the time the machine slept this turn, for
    comparing with the request's start."""
    return time.time() - turn_budget.slept_seconds(env)


def begun_in_time(call: hookkit.Call) -> bool:
    """The model began writing ``call`` before the request's time cap."""
    records = call.records()
    started = request_started(request_records(records))
    began = _writing_started(records, call.data.get("tool_use_id"))
    if started is None or began is None:
        return False
    # Where the sleep fell is unknown; taking it as before ``began`` only errs toward saving the write.
    return began - started - turn_budget.slept_seconds(call.env) <= pick_caps(request_records(records)).elapsed_sec


def pick_caps(records: Sequence[Mapping[str, Any]]) -> Caps:
    """The fast path for a concept question, else deep."""
    if query_route.classify(query_route.request_text(records)) == query_route.FAST:
        return FAST_CAPS
    return DEEP_CAPS


def exceeded(
    records: Sequence[Mapping[str, Any]], tool_use_id: str | None, now: float, caps: Caps | None = None,
) -> tuple[str, str, bool] | None:
    """(cap name, detail, in finishing reserve) of the first cap the request
    is over or has entered the reserve of, or None. Hard caps win."""
    caps = caps or pick_caps(records)
    window = request_window(records)
    calls = agent_calls_before(hookkit.responses_since_prompt(records, MARKER), tool_use_id)
    if calls >= caps.calls:
        return "작업자 호출", f"{calls}회 호출, 상한 {caps.calls}회", False
    started = request_started(records)
    if started is not None and now - started > caps.elapsed_sec:
        return ELAPSED_CAP, f"{int(now - started)}초 경과, 상한 {caps.elapsed_sec}초", False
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
    records = request_records(call.records())
    tool_use_id = call.data.get("tool_use_id")
    found = exceeded(records, tool_use_id, _awake_now(call.env))
    if found is None:
        return None
    responses = hookkit.responses_since_prompt(records, MARKER)
    repeated = any(use.denied and use.name in AGENT_TOOLS for response in responses for use in response.uses)
    return (*found, repeated)


def request_time_left(call: hookkit.Call) -> tuple[float, int] | None:
    """(seconds left, negative once past; elapsed cap) of the main's request, also for its worker's call."""
    if any(call.env.get(name) for name in NESTED_ENVS) or not call.data.get("transcript_path"):
        return None
    records = request_records(call.records())
    started = request_started(records)
    if started is None:
        return None
    cap = pick_caps(records).elapsed_sec
    return cap - (_awake_now(call.env) - started), cap


def time_left(call: hookkit.Call) -> tuple[int, int] | None:
    """(seconds left, elapsed cap) when the main's request is in the last slice of its time cap."""
    found = None if call.data.get("agent_id") else request_time_left(call)
    if found is None:
        return None
    left, cap = found
    return (math.ceil(left), cap) if 0 <= left <= finish_reserve(cap) else None


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name not in AGENT_TOOLS:
        return None
    found = reached(call)
    if found is None:
        return _check_closing(call)
    cap, detail, in_reserve, repeated = found
    template = REPEAT_REASON if repeated else FINISH_REASON if in_reserve else REASON
    reason = template.format(cap=cap, detail=detail)
    return hookkit.GuardResult(deny=reason, rule_id="agent_cap", match=cap)


def _check_closing(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_input.get("run_in_background") and turn_budget.background_enabled(call.env):
        return None
    found = time_left(call)
    if found is None:
        return None
    left, cap = found
    return hookkit.GuardResult(
        deny=CLOSING_REASON.format(left=left, cap=cap), rule_id="agent_closing", match=f"left={left}s",
    )


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
