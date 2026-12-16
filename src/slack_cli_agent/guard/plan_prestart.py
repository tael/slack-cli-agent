"""Hook side of the plan prestart: the bot launched the planner before the turn.

The bot (core/plan_prestart) writes the planner's raw plan to a per-turn file
whose path is in SCA_PLAN_PRESTART. This module reads that file and delivers
the plan to the main session once:

- at prompt submit, when the plan is ready: settled and injected as context;
- at the first planner or worker call, when it is not: the call waits for the
  file, settles the plan and refuses the call with the plan as the reason.

A failed, late or missing result leaves today's serial planner call in place.
Standard library only (plus the sibling hook modules).
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit, plan_agent
    from slack_cli_agent.guard.posttool import plan_agent_result
    from slack_cli_agent.guard.pretool import plan_gate
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from slack_cli_agent.guard import hookkit, plan_agent
    from slack_cli_agent.guard.posttool import plan_agent_result
    from slack_cli_agent.guard.pretool import plan_gate

#: Path of the bot-written result file; absent means the option is off.
ENV = plan_agent.PRESTART_ENV
TURN_ID_ENV = "TURN_ID"
RUNNING = "running"
SOURCE = "prestart"
DELIVERY_PROMPT = "prompt"
DELIVERY_GATE = "gate"
#: Start of the refusal reason that carries the plan; the escape cap counts only plan_agent_gate.MARKER.
DELIVERED_MARKER = "[계획 도착]"
RULE_ID = "plan_delivered"
CLAIM_SUFFIX = ".claimed"
#: Longest a gate call waits for a running result, past the bot's own limit.
WAIT_GRACE_SEC = 2.0
MAX_WAIT_SEC = 25.0
POLL_SEC = 0.2
#: How long a call that lost the claim waits for the winner to finish writing.
LOSER_WAIT_SEC = 2.0

PRESTART_FIRST_LINE = (
    f'- 유형이 short 가 아닌 요청이면 첫 도구로 Agent(subagent_type="{plan_agent.PLANNER_NAME}", '
    f'prompt="{plan_agent.PLACEHOLDER_PROMPT}") 를 한 번 부르고 돌아온 작업 순서대로 진행한다. '
    f'prompt 에는 "{plan_agent.PLACEHOLDER_PROMPT}" 한 단어만 넣는다. 요청은 이미 전달돼 있어 다시 쓰지 않는다. '
    "short 요청은 planner 와 작업자 없이 바로 답한다"
)
DELIVERED_REASON = (
    DELIVERED_MARKER + " 이 요청의 계획은 이미 만들어져 있어 호출은 실행하지 않았다. "
    "아래 계획대로 다음 응답부터 진행한다. planner 를 다시 부르지 않는다.\n\n"
)
DELIVERED_SHORT_REASON = (
    DELIVERED_MARKER + " 이 요청의 계획 유형은 short 다. 호출은 실행하지 않았다. "
    "planner 와 작업자 없이 바로 답한다."
)
DELIVERED_ELSEWHERE_REASON = (
    DELIVERED_MARKER + " 이 요청의 계획은 같은 응답의 다른 호출 거부 사유로 전달됐다. 호출은 실행하지 않았다. "
    "그 계획대로 다음 응답에 이 호출을 다시 낸다."
)


def _path(env: Mapping[str, str]) -> Path | None:
    value = str(env.get(ENV, "")).strip()
    return Path(value) if value else None


def read(env: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    """The bot's result record, or None when the file is absent, unreadable or another turn's."""
    source = env if env is not None else os.environ
    path = _path(source)
    if path is None:
        return None
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(result, dict):
        return None
    turn = str(source.get(TURN_ID_ENV, ""))
    return result if turn and result.get("turn_id") == turn else None


def _claim_path(path: Path) -> Path:
    return path.with_name(path.name + CLAIM_SUFFIX)


def claim(env: Mapping[str, str], delivery: str) -> bool:
    """Take the once-per-turn right to settle the result; False when another process or an earlier request has it."""
    path = _path(env)
    if path is None:
        return False
    try:
        fd = os.open(_claim_path(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        return False
    try:
        os.write(fd, delivery.encode())
    except OSError:
        pass
    finally:
        os.close(fd)
    return True


def claimed_by(env: Mapping[str, str]) -> str:
    """The delivery kind recorded by the claim, "" when unclaimed."""
    path = _path(env)
    if path is None:
        return ""
    try:
        return _claim_path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


def _claim_kind(env: Mapping[str, str]) -> str:
    """claimed_by, once the winner has written its kind: the file exists a moment before it has content."""
    deadline = time.time() + POLL_SEC
    kind = claimed_by(env)
    while not kind and time.time() < deadline:
        time.sleep(0.01)
        kind = claimed_by(env)
    return kind


def _note(transcript: str, result: Mapping[str, Any]) -> None:
    """Record the prestart outcome on the still-pending plan file for the serial path's record."""
    ps = plan_agent._plan_start()
    path = ps.plan_path(transcript)
    pending = plan_gate._read_plan(path, time.time())
    if pending is None:
        return
    pending["prestart_status"] = str(result.get("status") or "")
    pending["prestart_elapsed_sec"] = result.get("elapsed_sec")
    ps._write_json(path, pending)


def settle(transcript: str, result: Mapping[str, Any], *, delivery: str, wait_sec: float) -> str:
    """Settle the ready plan into the plan file; returns the plan block for the main ("" for a short plan)."""
    plan = json.loads(json.dumps(result["plan"]))
    record = plan_agent_result.build_record(transcript, "ok", plan, SOURCE)
    record.update({
        "status": "ok", "model": result.get("model") or plan_agent.PLANNER_MODEL,
        "elapsed_sec": result.get("elapsed_sec"), "finished_at": time.time(),
        "delivery": delivery, "wait_sec": round(wait_sec, 1),
        "prestart_status": "ok", "prestart_elapsed_sec": result.get("elapsed_sec"),
    })
    plan_agent_result.write(transcript, record)
    return plan_agent_result.plan_context(transcript)


def prompt_context(data: Mapping[str, Any], env: Mapping[str, str] | None = None) -> str:
    """The UserPromptSubmit context for a request whose plan file start() just made pending.

    Without the option this is the planner-first line alone."""
    source = env if env is not None else os.environ
    serial = plan_agent.PLANNER_FIRST_LINE.strip()
    result = read(source)
    if result is None:
        return serial
    transcript = str(data["transcript_path"])
    if result.get("status") == RUNNING:
        return PRESTART_FIRST_LINE
    if result.get("status") != "ok" or not isinstance(result.get("plan"), dict) or not claim(source, DELIVERY_PROMPT):
        with contextlib.suppress(Exception):
            _note(transcript, result)
        return serial
    try:
        return settle(transcript, result, delivery=DELIVERY_PROMPT, wait_sec=0.0)
    except Exception:  # noqa: BLE001 - the serial planner call takes over
        return serial


def _wait_for_result(call: hookkit.Call, result: dict[str, Any]) -> tuple[dict[str, Any] | None, float]:
    """The finished result and the seconds waited; None when it never finished in time."""
    started = time.time()
    if result.get("status") != RUNNING:
        return result, 0.0
    limit = float(result.get("started_at") or started) + float(result.get("timeout_sec") or 0) + WAIT_GRACE_SEC
    deadline = min(limit, started + MAX_WAIT_SEC)
    call.forget_records()
    while time.time() < deadline:
        time.sleep(POLL_SEC)
        current = read(call.env)
        if current is None:
            return None, time.time() - started
        if current.get("status") != RUNNING:
            return current, time.time() - started
    return None, time.time() - started


def _delivered_elsewhere(call: hookkit.Call, transcript: str) -> hookkit.GuardResult | None:
    """A call that lost the claim to a parallel call of the same response: it waits for the plan file to settle."""
    deadline = time.time() + LOSER_WAIT_SEC
    while time.time() < deadline:
        plan = plan_gate._read_plan(plan_gate.plan_path(transcript), time.time())
        if plan is not None and plan.get("status") == "ok":
            return hookkit.GuardResult(deny=DELIVERED_ELSEWHERE_REASON, rule_id=RULE_ID, match=f"tool={call.tool_name}")
        time.sleep(POLL_SEC / 4)
    return None


def deliver_at_gate(call: hookkit.Call, transcript: str) -> hookkit.GuardResult | None:
    """Refuse this planner or worker call with the plan as the reason; None leaves today's serial path.

    The caller has established that the call is the main session's and its plan is still open."""
    env = call.env
    result = read(env)
    if result is None:
        return None
    if claimed_by(env) == DELIVERY_GATE:
        return _delivered_elsewhere(call, transcript)
    finished, waited = _wait_for_result(call, result)
    if finished is None:
        _note(transcript, {"status": "timeout", "elapsed_sec": None})
        return None
    if finished.get("status") != "ok" or not isinstance(finished.get("plan"), dict):
        _note(transcript, finished)
        return None
    if not claim(env, DELIVERY_GATE):
        return _delivered_elsewhere(call, transcript) if _claim_kind(env) == DELIVERY_GATE else None
    try:
        context = settle(transcript, finished, delivery=DELIVERY_GATE, wait_sec=waited)
    except Exception:  # noqa: BLE001 - the serial planner call takes over
        return None
    reason = DELIVERED_REASON + context if context else DELIVERED_SHORT_REASON
    return hookkit.GuardResult(deny=reason, rule_id=RULE_ID, match=f"tool={call.tool_name}")
