"""With plan_prestart_wait off, a running planner holds no worker call; the plan follows a worker result."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_engine_agents import OWNER_TOOLS
from test_pipeline import build_pipeline, ok_response
from test_plan_agent import PLAN
from test_plan_prestart_hooks import (
    PLANNER_INPUT,
    WORKER_INPUT,
    _call,
    _env,
    _pending,
    _record,
    _result,
    _submit,
    _VirtualClock,
    result_path,
    transcript,
)

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.guard import plan_agent as pa
from slack_cli_agent.guard import plan_prestart as pp
from slack_cli_agent.guard.posttool import plan_agent_result as par
from slack_cli_agent.guard.pretool import plan_agent_gate as gate
from slack_cli_agent.guard.pretool import plan_gate as pg

__all__ = ["_env", "result_path", "transcript"]

LITE_PLAN = {"type": "lite", "branches": [], "change": {"target": "channels.json"}}


@pytest.fixture
def nowait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(pa.NOWAIT_ENV, "1")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _VirtualClock:
    virtual = _VirtualClock()
    monkeypatch.setattr(pp, "time", virtual)
    return virtual


def _returned(transcript: str, event: str = "PostToolUse", **extra: Any) -> dict[str, Any] | None:
    return par.handle({
        "transcript_path": transcript, "hook_event_name": event, "tool_name": "Agent",
        "tool_input": WORKER_INPUT, "tool_response": {"content": [{"type": "text", "text": "a"}]}, **extra,
    })


def _context(reply: dict[str, Any] | None) -> str:
    assert reply is not None
    return str(reply["hookSpecificOutput"]["additionalContext"])


@pytest.mark.usefixtures("nowait")
class TestPromptSubmit:
    def test_a_running_plan_is_not_waited_for_or_claimed(
        self, transcript: str, result_path: Path, clock: _VirtualClock,
        capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _result(result_path, pp.RUNNING)
        assert _submit(transcript, capsys, monkeypatch) == pp.NOWAIT_LINE
        assert clock.offset == 0
        assert _record(transcript)["status"] == "pending"
        assert pp.claimed_by({pa.PRESTART_ENV: str(result_path)}) == ""

    def test_a_ready_plan_is_still_delivered(
        self, transcript: str, result_path: Path,
        capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _result(result_path)
        assert _submit(transcript, capsys, monkeypatch).startswith(pg.INJECT_HEAD)
        assert _record(transcript)["delivery"] == pp.DELIVERY_PROMPT


@pytest.mark.usefixtures("nowait")
class TestGate:
    def test_a_worker_call_passes_at_once_while_the_plan_is_running(
        self, transcript: str, result_path: Path, clock: _VirtualClock,
    ) -> None:
        _pending(transcript)
        _result(result_path, pp.RUNNING)
        verdict = gate.check(_call(transcript, "Agent", WORKER_INPUT))
        assert verdict is not None and not verdict.deny and not verdict.context and verdict.updated_input is None
        assert clock.offset == 0 and _record(transcript)["status"] == "pending"

    def test_a_planner_call_still_waits(
        self, transcript: str, result_path: Path, clock: _VirtualClock,
    ) -> None:
        _pending(transcript)
        _result(result_path, pp.RUNNING)
        verdict = gate.check(_call(transcript, "Agent", PLANNER_INPUT))
        assert verdict is not None and verdict.context == pp.NO_PLAN_LINE
        assert clock.offset >= pp.LATE_SEC - 0.01

    def test_a_finished_plan_is_delivered_with_the_worker_call(
        self, transcript: str, result_path: Path,
    ) -> None:
        _pending(transcript)
        _result(result_path)
        verdict = gate.check(_call(transcript, "Agent", WORKER_INPUT))
        assert verdict is not None and verdict.context.startswith(pp.DELIVERED_MARKER)
        assert _record(transcript)["delivery"] == pp.DELIVERY_GATE


@pytest.mark.usefixtures("nowait")
class TestWorkerReturn:
    def test_the_compact_plan_arrives_with_the_worker_result(
        self, transcript: str, result_path: Path,
    ) -> None:
        _pending(transcript)
        _result(result_path)
        context = _context(_returned(transcript))
        assert context.startswith(pp.DELIVERED_MARKER)
        assert pg.INJECT_HEAD not in context and pg.INJECT_RETRY_DELEGATION not in context
        record = _record(transcript)
        assert record["status"] == "ok" and record["delivery"] == pp.DELIVERY_WORKER
        assert pg.injected_path(transcript).exists()
        assert pg.decide({"transcript_path": transcript}) == ("already", "")

    def test_intake_lines_are_in_the_compact_plan(
        self, transcript: str, result_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(pg.INTAKE_INJECT_ENV, "1")
        _pending(transcript)
        _result(result_path, plan={**PLAN, "output": {"form": "목록", "items": ["값"]}})
        assert pg.INJECT_HEAD_COMPACT in _context(_returned(transcript))

    def test_it_is_delivered_once(self, transcript: str, result_path: Path) -> None:
        _pending(transcript)
        _result(result_path)
        assert _returned(transcript) is not None
        assert _returned(transcript) is None

    def test_a_skipped_plan_is_settled_too(self, transcript: str, result_path: Path) -> None:
        _pending(transcript)
        pg.plan_path(transcript).write_text(json.dumps({"status": "skipped", "started_at": 0, "finished_at": 9e9}))
        _result(result_path)
        assert _context(_returned(transcript))
        assert _record(transcript)["status"] == "ok"

    def test_a_running_plan_is_left_pending_without_blocking(
        self, transcript: str, result_path: Path, clock: _VirtualClock,
    ) -> None:
        _pending(transcript)
        _result(result_path, pp.RUNNING)
        assert _returned(transcript) is None
        assert clock.offset == 0 and _record(transcript)["status"] == "pending"

    @pytest.mark.parametrize(("status", "age", "noted"), [
        (pp.RUNNING, pp.LATE_SEC + 1, pp.LATE_STATUS), ("timeout", 0.0, "timeout"),
    ])
    def test_a_plan_that_will_not_come_is_dropped_and_no_later_call_is_denied(
        self, transcript: str, result_path: Path, clock: _VirtualClock, status: str, age: float, noted: str,
    ) -> None:
        _pending(transcript)
        _result(result_path, status, started_at=clock.time() - age)
        assert _context(_returned(transcript)) == pp.NO_PLAN_LINE
        record = _record(transcript)
        assert record["status"] == "skipped" and record["prestart_status"] == noted
        verdict = gate.check(_call(transcript, "Agent", WORKER_INPUT))
        assert verdict is not None and not verdict.deny

    def test_a_worker_call_passes_while_the_worker_delivery_is_being_written(
        self, transcript: str, result_path: Path, clock: _VirtualClock,
    ) -> None:
        _pending(transcript)
        _result(result_path)
        assert pp.claim({pa.PRESTART_ENV: str(result_path)}, pp.DELIVERY_WORKER)
        verdict = gate.check(_call(transcript, "Agent", WORKER_INPUT))
        assert verdict is not None and not verdict.deny and clock.offset == 0

    def test_a_late_planner_call_after_a_delivery_is_not_denied(
        self, transcript: str, result_path: Path,
    ) -> None:
        _pending(transcript)
        _result(result_path)
        _returned(transcript)
        assert gate.check(_call(transcript, "Agent", PLANNER_INPUT)) is None

    def test_a_worker_s_own_call_settles_nothing(self, transcript: str, result_path: Path) -> None:
        _pending(transcript)
        _result(result_path)
        assert _returned(transcript, agent_id="w1") is None
        assert _record(transcript)["status"] == "pending"

    def test_a_failed_worker_call_carries_the_plan_under_its_own_event(
        self, transcript: str, result_path: Path,
    ) -> None:
        _pending(transcript)
        _result(result_path)
        reply = _returned(transcript, event="PostToolUseFailure")
        assert reply is not None and reply["hookSpecificOutput"]["hookEventName"] == "PostToolUseFailure"


class TestLateLitePlan:
    """A lite verdict that lands after a worker ran must not narrow the calls that follow."""

    @pytest.fixture(autouse=True)
    def _lite(self, nowait: None, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SCA_LITE_OPEN", "1")

    def _lite_result(self, path: Path) -> None:
        _result(path, plan=LITE_PLAN)

    def test_at_the_worker_return_it_becomes_branch(self, transcript: str, result_path: Path) -> None:
        _pending(transcript)
        self._lite_result(result_path)
        _returned(transcript)
        record = _record(transcript)
        assert record["type"] == "branch" and record["lite_promoted"] and "change" not in record

    def test_at_the_gate_after_a_passed_worker_it_becomes_branch(
        self, transcript: str, result_path: Path,
    ) -> None:
        _pending(transcript)
        _result(result_path, pp.RUNNING)
        assert gate.check(_call(transcript, "Agent", WORKER_INPUT)) is not None
        self._lite_result(result_path)
        verdict = gate.check(_call(transcript, "Agent", WORKER_INPUT))
        assert verdict is not None and not verdict.deny
        assert _record(transcript)["type"] == "branch"

    def test_at_the_first_call_it_stays_lite(self, transcript: str, result_path: Path) -> None:
        _pending(transcript)
        self._lite_result(result_path)
        gate.check(_call(transcript, "Agent", WORKER_INPUT))
        assert _record(transcript)["type"] == "lite"


class TestDefaultStillWaits:
    def test_the_worker_return_settles_nothing(self, transcript: str, result_path: Path) -> None:
        _pending(transcript)
        _result(result_path)
        assert _returned(transcript) is None
        assert _record(transcript)["status"] == "pending"

    def test_the_setting_defaults_to_wait(self) -> None:
        assert RuntimeSettings().plan_prestart_wait is True

    @pytest.mark.parametrize(("wait", "sent"), [(True, None), (False, "1")])
    def test_only_turning_it_off_reaches_the_turn_env(
        self, tmp_path: Path, wait: bool, sent: str | None,
    ) -> None:
        pipeline, _ = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline._plan_gate_responses = 3
        pipeline._can_delegate = lambda tools: True
        pipeline._plan_prestart_wait = wait
        assert pipeline._plan_gate_env("owner", None, OWNER_TOOLS).get(pa.NOWAIT_ENV) == sent

    def test_the_env_name_passes_the_engine_allow_list(self) -> None:
        assert pa.NOWAIT_ENV in ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS
