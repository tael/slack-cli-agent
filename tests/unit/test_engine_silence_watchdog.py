"""A warm engine that gives no output after its prompt, and the record of who ended an engine."""

from __future__ import annotations

import os
import signal
import sys
from typing import Any, cast

import pytest

from slack_cli_agent.core.audit_engine_timing import ENGINE_TIMING_RAW_KEY, engine_timing_audit_fields
from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.engine.run_timing import RunTiming, with_engine_timing
from slack_cli_agent.engine.signal_ledger import (
    LEDGER,
    SOURCE_CANCELLED,
    SOURCE_SILENCE_WATCHDOG,
    SignalLedger,
    exit_cause,
)
from slack_cli_agent.engine.stream import StreamedProcess
from slack_cli_agent.engine.stream_json import EngineSilent, StreamJsonRun
from slack_cli_agent.engine.warm import MISS_SILENT_ENGINE, WarmTurn, with_warm_outcome


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeProcess:
    pid = 4242

    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.sent: list[str] = []
        self.cancelled_with: list[str] = []

    def send_prompt(self, prompt: str) -> None:
        self.sent.append(prompt)

    def result(self, silence_limit: float | None = None, on_silent: Any = None) -> Any:
        self.limit = silence_limit
        self.on_silent = on_silent
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def cancel(self, source: str = SOURCE_CANCELLED) -> None:
        self.cancelled_with.append(source)


def _turn(process: FakeProcess, kill_sec: float = 60.0) -> WarmTurn:
    return WarmTurn(cast("Any", process), [], {}, "", None, "", 100.0, silence_kill_sec=kill_sec)


def test_a_silent_warm_engine_is_ended_and_the_call_runs_the_usual_way() -> None:
    process = FakeProcess(EngineSilent(4242, 60.0))
    turn = _turn(process)
    usual_calls: list[dict[str, Any]] = []

    def usual(cmd: list[str], **kwargs: Any) -> str:
        usual_calls.append(kwargs)
        return "usual"

    result = turn.run(["claude", "프롬프트"], "/work", 100.0, {"A": "1"}, fallback=usual)

    assert result == "usual"
    assert process.limit == 60.0
    assert process.cancelled_with == [SOURCE_SILENCE_WATCHDOG]
    assert turn.fell_back
    assert turn.fallback_reason == MISS_SILENT_ENGINE
    assert 0 < usual_calls[0]["timeout"] <= 100.0


def test_without_a_kill_limit_silence_is_reported_and_the_engine_is_left_running() -> None:
    done = StreamedProcess(["c"], 0, "out", "", output_truncated=False)
    process = FakeProcess(done)
    turn = _turn(process, kill_sec=0.0)

    assert turn.run(["claude", "p"], "/work", 100.0, None, fallback=lambda *_a, **_k: "usual") is done
    assert process.limit == 60.0
    assert process.on_silent is not None
    assert process.cancelled_with == []
    assert not turn.fell_back


def test_a_run_reports_silence_once_and_keeps_waiting() -> None:
    run = _idle_run()
    seen: list[float] = []

    def on_silent(limit: float) -> None:
        seen.append(limit)
        run.close_input()

    try:
        run.send("{}")
        run.result(0.0, on_silent)
    finally:
        run.cancel()

    assert seen == [0.0]
    assert "silence_flagged_at" in run._timing.as_dict()


def test_the_outcome_names_the_silent_engine_as_the_reason() -> None:
    process = FakeProcess(EngineSilent(4242, 60.0))
    turn = _turn(process)
    turn.run(["claude", "p"], "/work", 100.0, None, fallback=lambda *_a, **_k: "usual")

    response = with_warm_outcome(EngineResponse.failure("x", "nonzero_exit"), turn, "")

    assert response.raw["warm"] == {"hit": False, "miss": MISS_SILENT_ENGINE}


def test_an_engine_that_answers_in_time_is_not_touched() -> None:
    done = StreamedProcess(["c"], 0, "out", "", output_truncated=False)
    process = FakeProcess(done)
    turn = _turn(process)

    assert turn.run(["claude", "p"], "/work", 100.0, None, fallback=lambda *_a, **_k: "usual") is done
    assert process.cancelled_with == []
    assert not turn.fell_back


def test_no_time_left_after_the_silence_is_a_timeout() -> None:
    turn = _turn(FakeProcess(EngineSilent(4242, 60.0)))

    with pytest.raises(Exception) as caught:
        turn.run(["claude", "p"], "/work", 0.0, None, fallback=lambda *_a, **_k: "usual")
    assert type(caught.value).__name__ == "TimeoutExpired"


def test_silence_counts_from_the_prompt_and_ends_at_the_first_output() -> None:
    wall, mono = Clock(), Clock()
    timing = RunTiming(wall=wall, mono=mono)
    timing.on_event({"type": "system"})
    mono.now += 500
    assert not timing.silent_for(60)  # nothing was delivered yet

    timing.mark_sent()
    mono.now += 59
    assert not timing.silent_for(60)
    mono.now += 2
    assert timing.silent_for(60)

    timing.on_event({"type": "system", "subtype": "init"})
    assert not timing.silent_for(60)


def test_stamps_keep_only_what_happened() -> None:
    wall, mono = Clock(), Clock()
    timing = RunTiming(wall=wall, mono=mono)
    wall.now += 1
    timing.mark_sent()
    wall.now += 2
    timing.on_event({"type": "system"})
    assert timing.as_dict() == {"engine_start_at": 1000.0, "prompt_sent_at": 1001.0, "first_output_at": 1003.0}

    wall.now += 5
    timing.on_event({"type": "assistant"})
    assert timing.as_dict()["first_assistant_at"] == 1008.0


def test_audit_fields_add_the_waits_from_the_prompt() -> None:
    block = {
        "engine_start_at": 1000.0, "prompt_sent_at": 1001.0, "first_output_at": 1003.0, "first_assistant_at": 1008.0,
    }

    fields = engine_timing_audit_fields({ENGINE_TIMING_RAW_KEY: block})

    waits = {"prompt_to_first_output_sec": 2.0, "prompt_to_first_assistant_sec": 7.0}
    assert fields == {"engine_timing": {**block, **waits}}
    assert engine_timing_audit_fields({}) == {}
    assert engine_timing_audit_fields({ENGINE_TIMING_RAW_KEY: {}}) == {}


def test_a_response_gets_the_run_stamps_only_when_the_run_has_them() -> None:
    response = EngineResponse.failure("x", "nonzero_exit")
    stamped = StreamedProcess(["c"], 0, "", "", output_truncated=False).with_run(1, {"prompt_sent_at": 1.0})
    bare = StreamedProcess(["c"], 0, "", "", output_truncated=False)

    assert with_engine_timing(response, stamped).raw[ENGINE_TIMING_RAW_KEY] == {"prompt_sent_at": 1.0}
    assert with_engine_timing(response, bare) is response


def test_an_exit_by_sigterm_is_traced_to_the_sender() -> None:
    clock = Clock()
    ledger = SignalLedger(clock=clock)
    ledger.note(7, signal.SIGKILL, "deadline")
    ledger.note(8, signal.SIGTERM, "turn_stop")
    clock.now += 2.5

    assert exit_cause(8, 143, ledger) == "종료 주체=이 프로세스의 turn_stop (2.5초 전 SIGTERM 전송)"
    assert "외부" in exit_cause(7, 143, ledger)  # only a SIGKILL was sent to it
    assert "외부" in exit_cause(9, -signal.SIGTERM, ledger)
    assert "외부" in exit_cause(None, 143, ledger)
    assert exit_cause(8, 1, ledger) == ""
    assert exit_cause(8, 0, ledger) == ""


def test_the_ledger_keeps_a_bounded_history() -> None:
    ledger = SignalLedger(limit=2)
    for pid in (1, 2, 3):
        ledger.note(pid, signal.SIGTERM, "cancelled")

    assert ledger.last_term(1) is None
    assert ledger.last_term(3) is not None


def _idle_run() -> StreamJsonRun:
    body = "import sys; sys.stdin.read()"
    return StreamJsonRun([sys.executable, "-c", body], os.getcwd(), 60.0, None, lambda _out: True, stdin_input=True)


def test_a_run_with_no_output_after_its_prompt_raises_and_is_ended_with_a_named_sender() -> None:
    run = _idle_run()
    try:
        run.send("{}")
        with pytest.raises(EngineSilent) as caught:
            run.result(silence_limit=0.0)
        assert caught.value.pid == run.pid
    finally:
        run.cancel(SOURCE_SILENCE_WATCHDOG)

    sent = LEDGER.last_term(run.pid)
    assert sent is not None
    assert sent.source == SOURCE_SILENCE_WATCHDOG


def test_a_sigterm_from_outside_is_reported_as_external() -> None:
    body = "import time; time.sleep(60)"
    run = StreamJsonRun([sys.executable, "-c", body], os.getcwd(), 60.0, None, lambda _out: False)
    os.killpg(run.pid, signal.SIGTERM)

    done = run.result()

    assert done.returncode == -signal.SIGTERM
    assert done.pid == run.pid
    assert "외부" in exit_cause(done.pid, done.returncode)
