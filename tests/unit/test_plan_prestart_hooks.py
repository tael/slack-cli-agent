"""Plan prestart, hook side: prompt-time delivery, the gate wait and the serial fallback."""

from __future__ import annotations

import io
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from test_plan_agent import PLAN

from slack_cli_agent.core.plan_prestart import TIMEOUT_SEC
from slack_cli_agent.engine.guard_hooks import GUARD_DISPATCH_TIMEOUT_SEC, guard_hook_settings
from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard import plan_agent as pa
from slack_cli_agent.guard import plan_prestart as pp
from slack_cli_agent.guard import plan_start as ps
from slack_cli_agent.guard.posttool import plan_agent_result as par
from slack_cli_agent.guard.pretool import plan_agent_gate as gate
from slack_cli_agent.guard.pretool import plan_gate as pg
from slack_cli_agent.observability import guard_deny_notify as notify
from slack_cli_agent.storage.atomic_file import write_text_atomic

OLD_PRESTART_LIMIT_SEC = 20.0
REQUEST = "세 가지를 알려줘"
TURN = "C1:1.5"
PLANNER_INPUT = {"subagent_type": "planner", "description": "계획", "prompt": "plan"}
WORKER_INPUT = {
    "subagent_type": "lookup",
    "prompt": "범위: a.json 목표: 값 확인 종료: 찾으면 멈춘다",
    "target": "a.json",
    "stop_condition": "찾으면 멈춘다",
    "output_format": "한 줄",
}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (ps.WORKFLOWS_ENV, ps.REFINE_ENV, ps.STEPS_ENV, pa.PRESTART_ENV, "SCA_STATE_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PLAN_GATE", "3")
    monkeypatch.setenv("AGENT_DELEGATION", "lookup,analyst")
    monkeypatch.setenv(ps.INTAKE_ENV, "1")
    monkeypatch.setenv(ps.INTAKE_SCHEMA_ENV, "2")
    monkeypatch.setenv("TURN_ID", TURN)


@pytest.fixture
def transcript(tmp_path: Path) -> str:
    return str(tmp_path / "s.jsonl")


@pytest.fixture
def result_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "prestart.json"
    monkeypatch.setenv(pa.PRESTART_ENV, str(path))
    return path


class _VirtualClock:
    """Sleeping moves time forward without waiting."""

    def __init__(self) -> None:
        self.offset = 0.0

    def time(self) -> float:
        return time.time() + self.offset

    def sleep(self, seconds: float) -> None:
        self.offset += seconds


def _result(path: Path, status: str = "ok", **extra: Any) -> None:
    record: dict[str, Any] = {
        "turn_id": TURN, "status": status, "plan": json.loads(json.dumps(PLAN)) if status == "ok" else None,
        "model": "haiku", "started_at": time.time(), "timeout_sec": 20.0, "elapsed_sec": 9.9,
        "finished_at": time.time(), **extra,
    }
    # The bot writes this file atomically; a plain write_text lets the gate's poll read it half written.
    write_text_atomic(path, json.dumps(record))


def _submit(transcript: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"transcript_path": transcript, "prompt": REQUEST})))
    ps.main(["plan_start.py"])
    out = capsys.readouterr().out
    return str(json.loads(out)["hookSpecificOutput"]["additionalContext"]) if out else ""


def _record(transcript: str) -> dict[str, Any]:
    return json.loads(ps.plan_path(transcript).read_text(encoding="utf-8"))


def ps_hook_timeout() -> int:
    hooks = guard_hook_settings()["hooks"]["UserPromptSubmit"][0]["hooks"]
    return int(hooks[0]["timeout"])


def _pending(transcript: str) -> None:
    Path(transcript).parent.mkdir(parents=True, exist_ok=True)
    ps.prompt_path(transcript).write_text(REQUEST, encoding="utf-8")
    ps.plan_path(transcript).write_text(json.dumps({"status": "pending", "started_at": time.time()}))


def _call(transcript: str, tool: str, tool_input: dict[str, Any]) -> hookkit.Call:
    return hookkit.Call({"transcript_path": transcript, "tool_name": tool, "tool_input": tool_input})


class TestPromptSubmit:
    def test_without_the_env_the_output_is_todays(
        self, transcript: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        assert _submit(transcript, capsys, monkeypatch) == pa.PLANNER_FIRST_LINE.strip()
        assert _record(transcript)["status"] == "pending"

    def test_a_ready_plan_is_injected_and_settled_without_the_planner_line(
        self, transcript: str, result_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _result(result_path)
        out = _submit(transcript, capsys, monkeypatch)
        assert out.startswith(pg.INJECT_HEAD) and pa.PLANNER_FIRST_LINE.strip() not in out
        record = _record(transcript)
        assert record["status"] == "ok" and record["delivery"] == "prompt" and record["wait_sec"] == 0
        assert record["source"] == "prestart" and record["prestart_status"] == "ok"
        assert record["prestart_elapsed_sec"] == 9.9 and record["finished_at"] > 0
        assert not ps.prompt_path(transcript).exists()

    def test_a_running_plan_that_outlasts_the_late_limit_goes_on_without_a_plan_at_prompt_submit(
        self, transcript: str, result_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        clock = _VirtualClock()
        monkeypatch.setattr(pp, "time", clock)
        _result(result_path, pp.RUNNING, timeout_sec=TIMEOUT_SEC)
        out = _submit(transcript, capsys, monkeypatch)
        assert out == pp.NO_PLAN_LINE
        assert pp.LATE_SEC - 0.01 <= clock.offset < pp.LATE_SEC + 1
        record = _record(transcript)
        assert record["status"] == "skipped" and record["prestart_status"] == pp.LATE_STATUS
        assert record["delivery"] == pp.DELIVERY_LATE
        assert pp.claimed_by({pa.PRESTART_ENV: str(result_path)}) == pp.DELIVERY_LATE

    def test_a_running_plan_that_finishes_during_the_wait_is_delivered_without_a_planner_call(
        self, transcript: str, result_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        finish_after = 6.0

        class FinishingClock(_VirtualClock):
            def sleep(self, seconds: float) -> None:
                super().sleep(seconds)
                if self.offset >= finish_after:
                    _result(result_path, elapsed_sec=finish_after, timeout_sec=TIMEOUT_SEC)

        monkeypatch.setattr(pp, "time", FinishingClock())
        _result(result_path, pp.RUNNING, timeout_sec=TIMEOUT_SEC)
        out = _submit(transcript, capsys, monkeypatch)
        assert out.startswith(pg.INJECT_HEAD)
        assert pp.NO_PLAN_LINE not in out and pa.PLANNER_FIRST_LINE.strip() not in out
        record = _record(transcript)
        assert record["status"] == "ok" and record["delivery"] == "prompt"
        assert finish_after <= record["wait_sec"] < finish_after + 1

    def test_a_lite_plan_that_finishes_during_the_wait_tells_the_main_not_to_plan(
        self, transcript: str, result_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class FinishingClock(_VirtualClock):
            def sleep(self, seconds: float) -> None:
                super().sleep(seconds)
                record = json.loads(json.dumps({**PLAN, "type": "lite", "branches": [PLAN["branches"][0]]}))
                _result(result_path, plan=record)

        monkeypatch.setenv("SCA_LITE_OPEN", "1")
        monkeypatch.setattr(pp, "time", FinishingClock())
        _result(result_path, pp.RUNNING, timeout_sec=TIMEOUT_SEC)
        out = _submit(transcript, capsys, monkeypatch)
        assert out == pp.LITE_LINE
        assert _record(transcript)["delivery"] == "prompt"

    def test_the_prompt_wait_stays_under_the_prompt_hook_timeout(self) -> None:
        assert ps_hook_timeout() > pp.PROMPT_MAX_WAIT_SEC

    def test_a_failed_plan_falls_back_to_the_serial_line_and_is_noted(
        self, transcript: str, result_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _result(result_path, "timeout", elapsed_sec=20.0)
        assert _submit(transcript, capsys, monkeypatch) == pa.PLANNER_FIRST_LINE.strip()
        record = _record(transcript)
        assert record["status"] == "pending" and record["prestart_status"] == "timeout"

    def test_another_turns_result_is_ignored(
        self, transcript: str, result_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _result(result_path, turn_id="C9:9.9")
        assert _submit(transcript, capsys, monkeypatch) == pa.PLANNER_FIRST_LINE.strip()

    def test_a_used_result_is_not_used_by_the_next_submit_of_the_turn(
        self, transcript: str, result_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _result(result_path)
        _submit(transcript, capsys, monkeypatch)
        assert _submit(transcript, capsys, monkeypatch) == pa.PLANNER_FIRST_LINE.strip()
        assert _record(transcript)["status"] == "pending"

    def test_a_short_plan_injects_nothing(
        self, transcript: str, result_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _result(result_path)
        record = json.loads(result_path.read_text())
        record["plan"] = {"type": "short", "branches": []}
        result_path.write_text(json.dumps(record))
        assert _submit(transcript, capsys, monkeypatch) == ""
        assert _record(transcript)["status"] == "ok"


class TestGate:
    def test_planner_call_waits_for_a_running_plan_then_passes_with_it(
        self, transcript: str, result_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class PollClock:
            """Virtual time: the plan finishes during the third poll, so the wait never depends on the machine."""

            def __init__(self) -> None:
                self.offset = 0.0
                self.polls = 0

            def time(self) -> float:
                return time.time() + self.offset

            def sleep(self, seconds: float) -> None:
                self.offset += seconds
                self.polls += 1
                if self.polls == 3:
                    _result(result_path)

        monkeypatch.setattr(pp, "time", PollClock())
        _pending(transcript)
        _result(result_path, pp.RUNNING)
        result = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert result is not None and not result.deny
        assert result.context.startswith(pp.DELIVERED_MARKER) and pg.INJECT_HEAD in result.context
        assert result.rule_id == pp.RULE_ID and not result.context.startswith(gate.MARKER)
        assert result.updated_input is not None and result.updated_input["prompt"] == pp.PLANNER_NOOP_PROMPT
        assert result.updated_input["run_in_background"] is False
        record = _record(transcript)
        assert record["status"] == "ok" and record["delivery"] == "gate" and 0.3 <= record["wait_sec"] < 5

    def test_a_worker_call_first_gets_the_same_delivery(self, transcript: str, result_path: Path) -> None:
        _pending(transcript)
        _result(result_path)
        result = gate.check(_call(transcript, "Agent", dict(WORKER_INPUT)))
        assert result is not None and not result.deny and result.context.startswith(pp.DELIVERED_MARKER)
        assert pg.INJECT_HEAD in result.context and result.updated_input is None
        assert _record(transcript)["wait_sec"] == 0

    def test_after_delivery_calls_go_through(self, transcript: str, result_path: Path) -> None:
        _pending(transcript)
        _result(result_path)
        gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert gate.check(_call(transcript, "Agent", dict(WORKER_INPUT))) is None

    def test_a_short_plan_passes_with_the_answer_directly_note(self, transcript: str, result_path: Path) -> None:
        _pending(transcript)
        _result(result_path)
        record = json.loads(result_path.read_text())
        record["plan"] = {"type": "short", "branches": []}
        result_path.write_text(json.dumps(record))
        result = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert result is not None and not result.deny and result.context == pp.DELIVERED_SHORT_REASON

    @pytest.mark.parametrize("status", ["timeout", "error:cli", "bad_output"])
    def test_a_failed_result_lets_the_planner_call_run_with_the_saved_request(
        self, transcript: str, result_path: Path, status: str,
    ) -> None:
        _pending(transcript)
        _result(result_path, status)
        result = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert result is not None and not result.deny and result.updated_input is not None
        assert result.updated_input["prompt"] == REQUEST and result.updated_input["run_in_background"] is False
        assert _record(transcript)["status"] == "pending" and _record(transcript)["prestart_status"] == status

    def test_a_failed_result_leaves_todays_denial_for_a_worker_call(self, transcript: str, result_path: Path) -> None:
        _pending(transcript)
        _result(result_path, "error:cli")
        result = gate.check(_call(transcript, "Agent", dict(WORKER_INPUT)))
        assert result is not None and result.deny.startswith(gate.MARKER)

    def test_a_missing_file_is_the_serial_path(self, transcript: str, result_path: Path) -> None:
        _pending(transcript)
        result = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert result is not None and not result.deny and (result.updated_input or {})["prompt"] == REQUEST

    def test_a_result_that_never_finishes_is_given_up_on(
        self, transcript: str, result_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class Clock:
            now = 1000.0

            def time(self) -> float:
                return self.now

            def sleep(self, seconds: float) -> None:
                self.now += seconds

        monkeypatch.setattr(pp, "time", Clock())
        _pending(transcript)
        _result(result_path, pp.RUNNING, timeout_sec=20.0, started_at=1000.0)
        result = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert result is not None and not result.deny
        assert _record(transcript)["prestart_status"] == pp.LATE_STATUS

    def test_a_plan_finishing_past_the_old_limit_is_delivered_to_the_gate(
        self, transcript: str, result_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        finish_after = 22.0
        assert finish_after > OLD_PRESTART_LIMIT_SEC

        class SlowPlanClock(_VirtualClock):
            def sleep(self, seconds: float) -> None:
                super().sleep(seconds)
                if self.offset >= finish_after:
                    _result(result_path, elapsed_sec=finish_after, timeout_sec=TIMEOUT_SEC)

        monkeypatch.setattr(pp, "time", SlowPlanClock())
        _pending(transcript)
        _result(result_path, pp.RUNNING, timeout_sec=TIMEOUT_SEC)
        result = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert result is not None and not result.deny
        assert result.updated_input is not None and result.updated_input["prompt"] == pp.PLANNER_NOOP_PROMPT
        record = _record(transcript)
        assert record["status"] == "ok" and record["delivery"] == "gate"
        assert finish_after <= record["wait_sec"] < finish_after + 1

    def test_a_plan_later_than_the_limit_lets_the_planner_call_through_as_a_no_op(
        self, transcript: str, result_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        clock = _VirtualClock()
        monkeypatch.setattr(pp, "time", clock)
        _pending(transcript)
        _result(result_path, pp.RUNNING, timeout_sec=TIMEOUT_SEC)
        result = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert result is not None and not result.deny and result.updated_input is not None
        assert result.updated_input["prompt"] == pp.PLANNER_NOOP_PROMPT
        assert result.context == pp.NO_PLAN_LINE and result.rule_id == "plan_dropped_late"
        assert pp.LATE_SEC - 0.01 <= clock.offset < pp.LATE_SEC + 1
        assert _record(transcript)["prestart_status"] == pp.LATE_STATUS

    def test_a_worker_call_after_the_plan_was_dropped_passes_without_waiting(
        self, transcript: str, result_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        clock = _VirtualClock()
        monkeypatch.setattr(pp, "time", clock)
        _pending(transcript)
        _result(result_path, pp.RUNNING, timeout_sec=TIMEOUT_SEC)
        assert gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT))) is not None
        waited = clock.offset
        worker = gate.check(_call(transcript, "Agent", {"subagent_type": "worker", "prompt": REQUEST}))
        assert worker is not None and not worker.deny and worker.updated_input is None
        assert worker.context == pp.NO_PLAN_LINE and clock.offset == waited

    def test_a_plan_that_finishes_just_inside_the_limit_is_still_delivered(
        self, transcript: str, result_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        finish_after = pp.LATE_SEC - 1

        class EdgeClock(_VirtualClock):
            def sleep(self, seconds: float) -> None:
                super().sleep(seconds)
                if self.offset >= finish_after:
                    _result(result_path, elapsed_sec=finish_after, timeout_sec=TIMEOUT_SEC)

        monkeypatch.setattr(pp, "time", EdgeClock())
        _pending(transcript)
        _result(result_path, pp.RUNNING, timeout_sec=TIMEOUT_SEC)
        result = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert result is not None and result.context != pp.NO_PLAN_LINE
        assert _record(transcript)["delivery"] == "gate"

    def test_the_late_limit_fits_the_bot_limit_and_both_hook_waits(self) -> None:
        assert pp.LATE_SEC <= TIMEOUT_SEC
        assert pp.LATE_SEC <= pp.PROMPT_MAX_WAIT_SEC < GUARD_DISPATCH_TIMEOUT_SEC
        assert pp.LATE_SEC <= pp.MAX_WAIT_SEC < GUARD_DISPATCH_TIMEOUT_SEC

    def test_another_turns_result_is_ignored(self, transcript: str, result_path: Path) -> None:
        _pending(transcript)
        _result(result_path, turn_id="C9:9.9")
        result = gate.check(_call(transcript, "Agent", dict(WORKER_INPUT)))
        assert result is not None and result.deny.startswith(gate.MARKER)

    def test_plan_delivered_never_denies_and_plan_first_still_does(
        self, transcript: str, result_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class VirtualClock:
            """Sleeping moves time forward without waiting, so the loser's poll costs no real time."""

            def __init__(self) -> None:
                self.offset = 0.0

            def time(self) -> float:
                return time.time() + self.offset

            def sleep(self, seconds: float) -> None:
                self.offset += seconds

        monkeypatch.setattr(pp, "time", VirtualClock())
        _pending(transcript)
        _result(result_path)
        for payload in (PLANNER_INPUT, WORKER_INPUT):
            _pending(transcript)
            claim = pp._claim_path(Path(os.environ[pp.ENV]))
            claim.unlink(missing_ok=True)
            result = gate.check(_call(transcript, "Agent", dict(payload)))
            assert result is not None and not result.deny and result.rule_id == pp.RULE_ID
        _pending(transcript)
        _result(result_path, "error:cli")
        denied = gate.check(_call(transcript, "Agent", dict(WORKER_INPUT)))
        assert denied is not None and denied.deny.startswith(gate.MARKER) and denied.rule_id == "plan_first"

    def test_the_claim_is_taken_once(self, result_path: Path) -> None:
        assert pp.claim(dict(os.environ), pp.DELIVERY_GATE) is True
        assert pp.claim(dict(os.environ), pp.DELIVERY_GATE) is False
        assert pp.claimed_by(dict(os.environ)) == pp.DELIVERY_GATE

    def test_a_call_that_lost_the_claim_passes_once_the_winner_settles(
        self, transcript: str, result_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _pending(transcript)
        _result(result_path)
        assert pp.claim(dict(os.environ), pp.DELIVERY_GATE)
        results: list[Any] = []
        waiting = threading.Event()
        delivered_elsewhere = pp._delivered_elsewhere

        def entered(call: hookkit.Call, transcript: str) -> hookkit.GuardResult | None:
            waiting.set()
            return delivered_elsewhere(call, transcript)

        # Settle only after the loser is polling: settling first closes the plan and the gate lets the call through.
        monkeypatch.setattr(pp, "_delivered_elsewhere", entered)
        # A loaded CI runner can take longer than the real wait between entering and settling.
        monkeypatch.setattr(pp, "LOSER_WAIT_SEC", 30.0)

        def loser() -> None:
            results.append(gate.check(_call(transcript, "Agent", dict(WORKER_INPUT))))

        thread = threading.Thread(target=loser)
        thread.start()
        assert waiting.wait(10)
        pp.settle(transcript, json.loads(result_path.read_text()), delivery=pp.DELIVERY_GATE, wait_sec=0.0)
        thread.join(10)
        assert results and results[0] is not None and not results[0].deny
        assert results[0].context == pp.DELIVERED_ELSEWHERE_REASON

    def test_the_ledger_is_written_once(
        self, transcript: str, result_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        calls: list[str] = []

        def write_ledger(*a: Any, **k: Any) -> str:
            calls.append("w")
            return "none"

        monkeypatch.setattr(ps, "_write_ledger", write_ledger)
        monkeypatch.setenv(ps.STEPS_ENV, "1")
        _pending(transcript)
        _result(result_path)
        gate.check(_call(transcript, "Agent", dict(WORKER_INPUT)))
        gate.check(_call(transcript, "Agent", dict(WORKER_INPUT)))
        assert calls == ["w"]

    def test_delivery_is_not_counted_by_the_escape_cap(self) -> None:
        assert not pp.DELIVERED_MARKER.startswith(gate.MARKER) and pp.DELIVERED_MARKER != gate.MARKER
        assert pp.DELIVERED_MARKER not in gate.MARKER


class TestDispatcher:
    def test_delivery_is_a_context_reply_without_deny(self, transcript: str, result_path: Path) -> None:
        from slack_cli_agent.guard.pretool import dispatch

        _pending(transcript)
        _result(result_path)
        reply = hookkit.run_guards(dispatch.guards(), _call(transcript, "Agent", dict(WORKER_INPUT)))
        assert reply is not None
        out = reply["hookSpecificOutput"]
        assert "permissionDecision" not in out and pp.DELIVERED_MARKER in out["additionalContext"]
        assert pg.INJECT_HEAD in out["additionalContext"]
        assert pg.decide({"transcript_path": transcript})[0] == "already"


class TestNotify:
    def test_a_delivery_deny_is_not_notified(self) -> None:
        line = json.dumps({"decision": "deny", "rule_id": pp.RULE_ID, "reason": "x", "guard": gate.NAME}).encode()
        assert notify._parse(line) is None
        other = json.dumps({"decision": "deny", "rule_id": "plan_first", "reason": "x", "guard": gate.NAME}).encode()
        assert notify._parse(other) is not None


class TestResult:
    def test_a_placeholder_prompt_is_accepted_only_with_the_prestart_and_a_saved_request(
        self, transcript: str, result_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _pending(transcript)
        data = {
            "hook_event_name": "PostToolUse", "transcript_path": transcript, "tool_name": "Agent",
            "tool_input": dict(PLANNER_INPUT),
            "tool_response": {"status": "completed", "content": [{"type": "text", "text": json.dumps(PLAN)}]},
        }
        monkeypatch.delenv(pa.PRESTART_ENV)
        par.handle(json.loads(json.dumps(data)))
        assert _record(transcript)["status"] == "bad_input"
        _pending(transcript)
        monkeypatch.setenv(pa.PRESTART_ENV, str(result_path))
        par.handle(json.loads(json.dumps(data)))
        assert _record(transcript)["status"] == "ok"

    def test_the_serial_record_keeps_the_prestart_note(self, transcript: str, result_path: Path) -> None:
        _pending(transcript)
        _result(result_path, "error:cli")
        gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        par.handle({
            "hook_event_name": "PostToolUse", "transcript_path": transcript, "tool_name": "Agent",
            "tool_input": {**PLANNER_INPUT, "prompt": REQUEST},
            "tool_response": {"status": "completed", "content": [{"type": "text", "text": json.dumps(PLAN)}]},
        })
        record = _record(transcript)
        assert record["status"] == "ok" and record["source"] == "agent" and record["prestart_status"] == "error:cli"


def test_prompt_context_without_prestart_file_skips_the_prestart_module(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """The planner-first line is a plan_agent constant: plan_prestart is not reached."""
    def unreachable(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("plan_prestart reached without a prestart result file")

    monkeypatch.setattr(pp, "prompt_context", unreachable)
    data = {"transcript_path": str(tmp_path / "s.jsonl")}
    assert pa.prompt_context(data) == pa.PLANNER_FIRST_LINE.strip()
