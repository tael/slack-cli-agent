"""The session gate in front of every claude spawn, the shutdown drain and the audit carve-out."""

from __future__ import annotations

import json
from typing import Any

import pytest

from slack_cli_agent.core.audit_execution_path import SESSION_GATE_KEY, engine_tail_sec
from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.engine.claude_interactive import exit_handoff
from slack_cli_agent.engine.claude_interactive.exit_handoff import (
    PendingExits,
    SessionGate,
    gate_on_session_exit,
    wait_for_session_exit,
    with_session_gate,
)
from slack_cli_agent.engine.claude_interactive.pty_driver import FakeClock, FakePtyBackend
from slack_cli_agent.observability.request_timing import RequestTiming, with_engine_tail

SID = "22222222-2222-2222-2222-222222222222"


def print_cmd(flag: str = "--resume") -> list[str]:
    return ["claude", "-p", "--output-format", "json", flag, SID, "--", "hi"]


def pending_session(pending: PendingExits) -> FakePtyBackend:
    backend = FakePtyBackend([])
    pending.begin(SID, backend)
    return backend


@pytest.mark.parametrize("flag", ["--resume", "--session-id"])
def test_a_print_spawn_waits_for_the_pending_exit_then_kills_it(flag: str) -> None:
    clock = FakeClock()
    pending = PendingExits()
    old = pending_session(pending)
    waited = wait_for_session_exit(print_cmd(flag), pending_exits=pending, clock=clock)
    assert waited >= exit_handoff.GATE_BUDGET_S
    assert old.terminated


def test_a_finished_exit_costs_no_wait() -> None:
    clock = FakeClock()
    pending = PendingExits()
    entry = pending.begin(SID, FakePtyBackend([]))
    pending.finish(SID, entry)
    assert wait_for_session_exit(print_cmd(), pending_exits=pending, clock=clock) == 0.0
    assert clock.sleeps == []


def test_a_command_without_a_session_id_is_not_gated() -> None:
    assert wait_for_session_exit(["claude", "-p", "--", "hi"], pending_exits=PendingExits(), clock=FakeClock()) == 0.0


def test_other_sessions_are_not_waited_on() -> None:
    clock = FakeClock()
    pending = PendingExits()
    pending_session(pending)
    assert pending.wait("another-session", clock) is True
    assert clock.sleeps == []


def test_wrapper_gates_before_the_spawn_and_shortens_its_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    def fake_wait(cmd: list[str], timeout: float = 0.0, **_: Any) -> float:
        order.append("wait")
        return 2.5

    monkeypatch.setattr(exit_handoff, "wait_for_session_exit", fake_wait)

    def execute(cmd: list[str], *, timeout: float, cwd: str) -> str:
        order.append(f"spawn:{timeout}")
        return "done"

    gated, gate = gate_on_session_exit(execute)
    assert gated(print_cmd(), cwd="/w", timeout=30.0) == "done"
    assert order == ["wait", "spawn:27.5"]
    assert gate.waited_sec == 2.5


def test_response_records_the_gate_wait_only_when_there_was_one() -> None:
    response = EngineResponse(
        ok=True, body="x", session_id=None, model_actual=None, elapsed=0.0, turns=None, usage=None,
    )
    assert with_session_gate(response, SessionGate(0.0)) is response
    assert with_session_gate(response, SessionGate(2.5)).raw[SESSION_GATE_KEY] == 2.5


def test_gate_wait_is_carved_out_of_startup_and_the_parts_still_sum() -> None:
    raw = {SESSION_GATE_KEY: 2.5}
    tail = engine_tail_sec(raw)
    assert tail == {SESSION_GATE_KEY: 2.5}
    timing = RequestTiming(elapsed_sec=10.0, startup_sec=4.0, model_api_sec=6.0)
    out = with_engine_tail(timing, tail)
    assert out.session_gate_sec == 2.5 and out.startup_sec == 1.5
    assert out.parts_sum == pytest.approx(10.0)
    assert out.as_audit_dict()["session_gate_sec"] == 2.5


def test_gate_wait_is_capped_by_the_startup_it_comes_out_of() -> None:
    out = with_engine_tail(RequestTiming(elapsed_sec=3.0, startup_sec=1.0, model_api_sec=2.0), {SESSION_GATE_KEY: 9.0})
    assert out.session_gate_sec == 1.0 and out.startup_sec == 0.0
    assert out.parts_sum == pytest.approx(3.0)


def test_interactive_block_and_gate_report_together() -> None:
    raw = {SESSION_GATE_KEY: 1.0, "interactive": {"tail_sec": {"completion_wait_sec": 2.0}}}
    assert engine_tail_sec(raw) == {"completion_wait_sec": 2.0, SESSION_GATE_KEY: 1.0}
    assert json.dumps(engine_tail_sec({})) == "{}"


def test_shutdown_drain_waits_for_pending_exits_and_gives_up_at_the_budget() -> None:
    clock = FakeClock()
    pending = PendingExits()
    assert pending.wait_all(clock) is True
    entry = pending.begin(SID, FakePtyBackend([]))
    assert pending.wait_all(clock, budget_s=1.0) is False
    assert clock.time >= 1.0
    pending.finish(SID, entry)
    assert pending.wait_all(clock) is True


def test_cost_backfill_sink_failure_is_logged_not_raised() -> None:
    def broken(**fields: Any) -> None:
        raise OSError("disk")

    exit_handoff.CostBackfill(sink=broken).record(session_id="s")


def test_cost_backfill_without_a_sink_drops_the_record() -> None:
    exit_handoff.CostBackfill().record(session_id="s")
