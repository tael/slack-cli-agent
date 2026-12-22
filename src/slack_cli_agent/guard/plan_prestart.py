"""Hook side of the plan prestart: the bot launched the planner before the turn.

The bot (core/plan_prestart) writes the planner's raw plan to a per-turn file
whose path is in SCA_PLAN_PRESTART. This module reads that file and delivers
the plan to the main session once:

- at prompt submit, when the plan is ready: settled and injected as context;
- at the first planner or worker call, when it is not: the call waits for the
  file, settles the plan and lets the call through with the plan as context.

A failed or missing result leaves today's serial planner call in place. A plan
still running LATE_SEC after the planner started is dropped: the main goes on
without a plan and no planner call is run in its place.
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
    from slack_cli_agent.guard import hookkit, lite, lite_change, plan_agent
    from slack_cli_agent.guard.posttool import plan_agent_result
    from slack_cli_agent.guard.pretool import plan_gate
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from slack_cli_agent.guard import hookkit, lite, lite_change, plan_agent
    from slack_cli_agent.guard.posttool import plan_agent_result
    from slack_cli_agent.guard.pretool import plan_gate

#: Path of the bot-written result file; absent means the option is off.
ENV = plan_agent.PRESTART_ENV
TURN_ID_ENV = "TURN_ID"
RUNNING = "running"
SOURCE = "prestart"
DELIVERY_PROMPT = "prompt"
DELIVERY_GATE = "gate"
DELIVERY_LATE = "late"
LATE_STATUS = "late"
#: Start of the context that carries the plan; the escape cap counts only plan_agent_gate.MARKER.
DELIVERED_MARKER = "[계획 도착]"
RULE_ID = "plan_delivered"
CLAIM_SUFFIX = ".claimed"
#: A plan still running this long after the planner started is dropped and the main goes on without it.
#: Chosen from the planner durations of the turns after the bot limit became 40s: about three in four
#: finish within it, and a wait beyond it costs more than the plan saves.
LATE_SEC = 25.0
MAX_WAIT_SEC = 45.0
#: Longest the prompt-submit hook waits for a running result; under that hook's own timeout.
PROMPT_MAX_WAIT_SEC = 38.0
POLL_SEC = 0.2
#: How long a call that lost the claim waits for the winner to finish writing.
LOSER_WAIT_SEC = 2.0

DELIVERED_REASON = (
    DELIVERED_MARKER + " 이 요청의 계획은 이미 만들어져 있다. "
    "아래 계획대로 진행한다. planner 를 다시 부르지 않는다.\n\n"
)
LITE_LINE = (
    DELIVERED_MARKER + " 이 요청은 lite 다. planner 를 부르지 않는다. "
    "도구 2회까지 직접 조회할 수 있고 3회째부터 일반 경로로 승격된다."
)
DELIVERED_SHORT_REASON = (
    DELIVERED_MARKER + " 이 요청의 계획 유형은 short 다. "
    "planner 와 작업자 없이 바로 답한다."
)
DELIVERED_ELSEWHERE_REASON = (
    DELIVERED_MARKER + " 이 요청의 계획은 같은 응답의 다른 호출로 전달됐다. 그 계획대로 진행한다."
)
NO_PLAN_LINE = (
    DELIVERED_MARKER + " 이 요청의 계획이 늦어 계획 없이 진행한다. "
    "planner 를 부르지 않고 요청을 바로 처리한다. 작업자는 필요하면 바로 부를 수 있다."
)
#: Replaces a planner call's prompt once the plan is delivered, so the planner does no second run.
PLANNER_NOOP_PROMPT = "이 요청의 계획은 이미 전달됐다. 도구를 쓰지 말고 '계획 전달됨' 한 줄만 답한다."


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
    ps = plan_agent._plan_start()
    pending = plan_gate._read_plan(ps.plan_path(transcript), time.time()) or {}
    record = plan_agent_result.build_record(transcript, "ok", plan, SOURCE)
    record.update({
        "status": "ok", "model": result.get("model") or plan_agent.PLANNER_MODEL,
        "elapsed_sec": result.get("elapsed_sec"), "finished_at": time.time(),
        "delivery": delivery, "wait_sec": round(wait_sec, 1),
        "prestart_status": "ok", "prestart_elapsed_sec": result.get("elapsed_sec"),
    })
    if lite.is_lite(record):
        record["started_at"] = pending.get("started_at") or time.time()
        plan_agent_result.write(transcript, record)
        return lite_change.guide_text(record) or LITE_LINE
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
    waited = 0.0
    if result.get("status") == RUNNING:
        finished, waited = wait_running(source, result, PROMPT_MAX_WAIT_SEC)
        if finished is None:
            return _drop_late(source, transcript)
        result = finished
    if result.get("status") != "ok" or not isinstance(result.get("plan"), dict) or not claim(source, DELIVERY_PROMPT):
        with contextlib.suppress(Exception):
            _note(transcript, result)
        return serial
    try:
        return settle(transcript, result, delivery=DELIVERY_PROMPT, wait_sec=waited)
    except Exception:  # noqa: BLE001 - the serial planner call takes over
        return serial


def _drop_late(env: Mapping[str, str], transcript: str) -> str:
    """Give up on the running plan: settle the request as skipped and tell the main to go on without it."""
    if not claim(env, DELIVERY_LATE) and claimed_by(env) not in ("", DELIVERY_LATE):
        return plan_agent.PLANNER_FIRST_LINE.strip()
    with contextlib.suppress(Exception):
        _note(transcript, {"status": LATE_STATUS, "elapsed_sec": None})
        ps = plan_agent._plan_start()
        pending = plan_gate._read_plan(ps.plan_path(transcript), time.time()) or {}
        dropped = {"status": "skipped", "delivery": DELIVERY_LATE, "finished_at": time.time()}
        ps._write_json(ps.plan_path(transcript), {**pending, **dropped})
    return NO_PLAN_LINE


def wait_running(
    env: Mapping[str, str], result: dict[str, Any], max_wait_sec: float = MAX_WAIT_SEC, on_wait: Any = None,
) -> tuple[dict[str, Any] | None, float]:
    """The finished result and the seconds waited; None when it never finished in time."""
    started = time.time()
    if result.get("status") != RUNNING:
        return result, 0.0
    deadline = min(float(result.get("started_at") or started) + LATE_SEC, started + max_wait_sec)
    if on_wait is not None:
        on_wait()
    while time.time() < deadline:
        time.sleep(POLL_SEC)
        current = read(env)
        if current is None:
            return None, time.time() - started
        if current.get("status") != RUNNING:
            return current, time.time() - started
    return None, time.time() - started


def _wait_for_result(call: hookkit.Call, result: dict[str, Any]) -> tuple[dict[str, Any] | None, float]:
    return wait_running(call.env, result, on_wait=call.forget_records)


def delivered_result(call: hookkit.Call, context: str) -> hookkit.GuardResult:
    """Pass the call with the delivered plan as additionalContext; never a deny.

    A planner call gets a no-op prompt: its reply is ignored because the plan is already settled."""
    updated = None
    if plan_agent.is_planner_call(call.tool_name, call.tool_input):
        updated = {**call.tool_input, "prompt": PLANNER_NOOP_PROMPT, "run_in_background": False}
    return hookkit.GuardResult(context=context, updated_input=updated, rule_id=RULE_ID, match=f"tool={call.tool_name}")


def _no_plan_result(call: hookkit.Call) -> hookkit.GuardResult:
    """Pass the call without a plan; a planner call is made a no-op so no serial planner runs."""
    result = delivered_result(call, NO_PLAN_LINE)
    return hookkit.GuardResult(
        context=result.context, updated_input=result.updated_input, rule_id="plan_dropped_late", match=result.match,
    )


def _delivered_elsewhere(call: hookkit.Call, transcript: str) -> hookkit.GuardResult | None:
    """A call that lost the claim to a parallel call of the same response: it waits for the plan file to settle."""
    deadline = time.time() + LOSER_WAIT_SEC
    while time.time() < deadline:
        plan = plan_gate._read_plan(plan_gate.plan_path(transcript), time.time())
        if plan is not None and plan.get("status") == "ok":
            return delivered_result(call, DELIVERED_ELSEWHERE_REASON)
        time.sleep(POLL_SEC / 4)
    return None


def deliver_at_gate(call: hookkit.Call, transcript: str) -> hookkit.GuardResult | None:
    """Pass this planner or worker call with the plan as context; None leaves today's serial path.

    The caller has established that the call is the main session's and its plan is still open."""
    env = call.env
    result = read(env)
    if result is None:
        return None
    kind = claimed_by(env)
    if kind == DELIVERY_GATE:
        return _delivered_elsewhere(call, transcript)
    if kind == DELIVERY_LATE:
        return _no_plan_result(call)
    finished, waited = _wait_for_result(call, result)
    if finished is None:
        _drop_late(env, transcript)
        return _no_plan_result(call)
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
    return delivered_result(call, reason)
