"""Hook side of the plan prestart: the bot launched the planner before the turn.

The bot (core/plan_prestart) writes the planner's raw plan to a per-turn file
whose path is in SCA_PLAN_PRESTART. This module reads that file and delivers
the plan to the main session once:

- at prompt submit, when the plan is ready: settled and injected as context;
- at the first planner or worker call, when it is not: the call waits for the
  file, settles the plan and lets the call through with the plan as context.

With SCA_PLAN_NOWAIT neither the prompt submit nor a worker call waits for a
running plan: the plan then comes with the first worker result that finds it
finished (guard/posttool/plan_agent_result), or with a later call.

A failed or missing result leaves today's serial planner call in place. A plan
still running LATE_SEC after the planner started is dropped: the main goes on
without a plan and no planner call is run in its place.
Standard library only (plus the sibling hook modules).
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from slack_cli_agent.guard.delegation import delegation_from_env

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
DELIVERY_WORKER = "worker"
LATE_STATUS = "late"
#: Start of the context that carries the plan; the escape cap counts only plan_agent_gate.MARKER.
DELIVERED_MARKER = "[계획 도착]"
RULE_ID = "plan_delivered"
CLAIM_SUFFIX = ".claimed"
#: Marks that a worker call went through without the plan.
PASSED_SUFFIX = ".passed"
#: Recorded on a lite verdict that arrived after a worker had already run.
LATE_LITE_REASON = "작업자 뒤에 계획 도착"
#: Plan-file keys: the change target of a demoted verdict, and the outcome of its parse at Stop.
LATE_CHANGE_KEY = "late_change"
LATE_CHECK_KEY = "late_change_check"
#: A plan still running this long after the planner started is dropped and the main goes on without it.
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
NOWAIT_LINE = (
    "[계획 준비 중] 이 요청의 계획은 만드는 중이다. 'planner 를 첫 도구로 부른다' 는 안내보다 이 줄이 우선한다. "
    "planner 를 부르지 않는다. 위임이 필요하면 바로 작업자를 부르고, 짧게 답할 요청은 바로 답한다. "
    "계획은 작업자 결과와 함께 온다."
)
WORKER_DELIVERED_REASON = DELIVERED_MARKER + " 이 요청의 계획이 작업자 결과와 함께 도착했다. planner 를 부르지 않는다."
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


def passed_path(path: Path) -> Path:
    return path.with_name(path.name + PASSED_SUFFIX)


def _mark_passed(env: Mapping[str, str]) -> None:
    path = _path(env)
    if path is not None:
        with contextlib.suppress(OSError):
            passed_path(path).touch(mode=0o600)


def _worker_passed(env: Mapping[str, str]) -> bool:
    path = _path(env)
    return path is not None and passed_path(path).exists()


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


def _settled_record(
    transcript: str, result: Mapping[str, Any], *, delivery: str, wait_sec: float, after_worker: bool,
) -> dict[str, Any]:
    """The plan file record of a ready plan. After a worker ran, a lite verdict becomes branch:
    its call limits would deny calls of a turn that already delegated."""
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
    if lite.is_lite(record) and after_worker:
        if change := lite_change.change_id(record):
            record[LATE_CHANGE_KEY] = change
        lite.keep_promoted(record, LATE_LITE_REASON)
    if lite.is_lite(record):
        record["started_at"] = pending.get("started_at") or time.time()
    return record


def settle(
    transcript: str, result: Mapping[str, Any], *, delivery: str, wait_sec: float, after_worker: bool = False,
) -> str:
    """Settle the ready plan into the plan file; returns the plan block for the main ("" for a short plan)."""
    record = _settled_record(
        transcript, result, delivery=delivery, wait_sec=wait_sec, after_worker=after_worker,
    )
    if lite.is_lite(record):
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
        if plan_agent.nowait_enabled(source):
            return NOWAIT_LINE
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


def _give_up(env: Mapping[str, str], transcript: str, result: Mapping[str, Any]) -> str:
    """Drop a plan that failed or ran past the late limit, so no later call is denied over it."""
    line = _drop_late(env, transcript)
    if result.get("status") != RUNNING:
        with contextlib.suppress(Exception):
            _note(transcript, result)
    return line


def _overdue(result: Mapping[str, Any]) -> bool:
    return time.time() >= float(result.get("started_at") or time.time()) + LATE_SEC


def _compact_context(transcript: str) -> str:
    """The criteria of the settled plan without its branches, which would ask the main to delegate again."""
    plan = plan_gate._read_plan(plan_gate.plan_path(transcript), time.time()) or {}
    parts = [WORKER_DELIVERED_REASON]
    if plan_gate.intake_inject_from_env() and plan_gate.has_compact_intake(plan):
        parts.append(plan_gate.render_compact(plan))
    if steps := plan_gate.steps_text(transcript, plan, delegation_from_env()):
        parts.append(steps)
    return "\n\n".join(parts)


def deliver_after_worker(transcript: str, env: Mapping[str, str] | None = None) -> str:
    """The context to add to a worker result for a plan still open; "" when there is nothing to say.

    Never waits: a running plan stays pending for a later call or result."""
    source = env if env is not None else os.environ
    result = read(source)
    if result is None:
        return ""
    _mark_passed(source)
    if claimed_by(source):
        return ""
    if result.get("status") == RUNNING:
        return _give_up(source, transcript, result) if _overdue(result) else ""
    if result.get("status") != "ok" or not isinstance(result.get("plan"), dict):
        return _give_up(source, transcript, result)
    if not claim(source, DELIVERY_WORKER):
        return ""
    # Before the plan file says ok, so plan_gate cannot inject the full plan beside this one.
    plan_gate._claim_flag(transcript, plan_gate.KIND_COMPACT if plan_gate.intake_inject_from_env() else "")
    record = _settled_record(transcript, result, delivery=DELIVERY_WORKER, wait_sec=0.0, after_worker=True)
    plan_agent_result.write(transcript, record)
    return _compact_context(transcript)


def _late_change_target(
    transcript: str, plan: Mapping[str, Any], env: Mapping[str, str],
) -> lite_change.Target | None:
    """The config a late lite verdict was about, whether a call settled that verdict or none did."""
    if plan.get(LATE_CHANGE_KEY):
        return lite_change.targets(env).get(str(plan[LATE_CHANGE_KEY]))
    result = read(env)
    found = plan_agent.planner_input(transcript)
    if plan.get("status") not in ("pending", "skipped") or result is None or found is None:
        return None
    if result.get("status") != "ok" or not isinstance(result.get("plan"), dict):
        return None
    verdict = json.loads(json.dumps(result["plan"]))
    lite.settle_type(verdict, {}, lite.current_request(found.request), env)
    return lite_change.change_target(verdict, env)


def late_change_block(transcript: str, env: Mapping[str, str] | None = None) -> str:
    """The Stop block when the config of a late single-change verdict fails its loader parse; "" otherwise.

    The main was never told it was a single change, so the parse runs here. It blocks once."""
    source = env if env is not None else os.environ
    if not transcript or not plan_agent.nowait_enabled(source):
        return ""
    path = plan_gate.plan_path(transcript)
    plan = plan_gate._read_plan(path, time.time())
    if plan is None or plan.get(LATE_CHECK_KEY) == "failed":
        return ""
    target = _late_change_target(transcript, plan, source)
    if target is None:
        return ""
    try:
        error = lite_change.run_verify(target)
    except (OSError, subprocess.SubprocessError):
        plan_agent._plan_start()._write_json(path, {**plan, LATE_CHECK_KEY: "error"})
        return ""
    plan_agent._plan_start()._write_json(path, {**plan, LATE_CHECK_KEY: "failed" if error else "ok"})
    return lite_change.parse_failed_reason(target, error) if error else ""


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
    is_worker = not plan_agent.is_planner_call(call.tool_name, call.tool_input)
    if kind == DELIVERY_WORKER and is_worker:
        # The worker result that claimed it carries the plan itself.
        return hookkit.GuardResult()
    if kind in (DELIVERY_GATE, DELIVERY_WORKER):
        return _delivered_elsewhere(call, transcript)
    if kind == DELIVERY_LATE:
        return _no_plan_result(call)
    nowait = plan_agent.nowait_enabled(env)
    if nowait and is_worker and result.get("status") == RUNNING:
        _mark_passed(env)
        return hookkit.GuardResult()
    after_worker = nowait and _worker_passed(env)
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
        context = settle(
            transcript, finished, delivery=DELIVERY_GATE, wait_sec=waited, after_worker=after_worker,
        )
    except Exception:  # noqa: BLE001 - the serial planner call takes over
        return None
    reason = DELIVERED_REASON + context if context else DELIVERED_SHORT_REASON
    return delivered_result(call, reason)
