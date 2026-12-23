"""A config change whose lite verdict arrived too late still gets its loader parse at Stop."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from test_plan_prestart_hooks import _env, _pending, _record, _result, result_path, transcript
from test_plan_prestart_nowait import LITE_PLAN, _returned

from slack_cli_agent.core.pipeline_plan_prestart import PlanStageMixin
from slack_cli_agent.guard import finish_hook, lite_change
from slack_cli_agent.guard import plan_agent as pa
from slack_cli_agent.guard import plan_prestart as pp
from slack_cli_agent.guard import plan_start as ps
from slack_cli_agent.storage.stop_outcome import OUTCOME_BLOCK

__all__ = ["_env", "result_path", "transcript"]

GOOD = '{"C1": {"effort": "low"}}'
BROKEN = '{"C1": '
CHANGE_REQUEST = "C1 채널의 effort 값을 low 로 바꿔 줘"


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "channels.json"
    path.write_text(GOOD, encoding="utf-8")
    for key, value in lite_change.env_for(True, {"channels.json": path}, sys.executable).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv(pa.NOWAIT_ENV, "1")
    return path


def _turn(transcript: str, result_path: Path, plan: dict[str, Any] = LITE_PLAN, status: str = "ok") -> None:
    _pending(transcript)
    ps.prompt_path(transcript).write_text(CHANGE_REQUEST, encoding="utf-8")
    _result(result_path, status, plan=plan)


def test_a_broken_config_is_blocked_at_stop_once(transcript: str, result_path: Path, config: Path) -> None:
    _turn(transcript, result_path)
    _returned(transcript)
    assert _record(transcript)["type"] == "branch"
    config.write_text(BROKEN, encoding="utf-8")
    reply, outcome = finish_hook._review_stop({"transcript_path": transcript})
    assert reply["decision"] == "block" and lite_change.verify_command(
        lite_change.targets()["channels.json"]) in reply["reason"]
    assert outcome == OUTCOME_BLOCK
    assert _record(transcript)["late_change_check"] == "failed"
    assert pp.late_change_block(transcript) == ""


def test_a_valid_config_passes_and_the_run_is_recorded(transcript: str, result_path: Path, config: Path) -> None:
    _turn(transcript, result_path)
    _returned(transcript)
    assert pp.late_change_block(transcript) == ""
    record = _record(transcript)
    assert record["late_change_check"] == "ok"
    assert PlanStageMixin._plan_prestart_fields(record)["plan_late_change_check"] == "ok"


def test_a_plan_no_call_ever_settled_is_still_checked(transcript: str, result_path: Path, config: Path) -> None:
    _turn(transcript, result_path)
    config.write_text(BROKEN, encoding="utf-8")
    assert pp.late_change_block(transcript)


@pytest.mark.parametrize("plan", [{"type": "branch", "branches": []}, {"type": "lite", "branches": []}])
def test_a_plan_without_a_change_runs_no_parse(
    transcript: str, result_path: Path, config: Path, plan: dict[str, Any],
) -> None:
    _turn(transcript, result_path, plan=plan)
    _returned(transcript)
    config.write_text(BROKEN, encoding="utf-8")
    assert pp.late_change_block(transcript) == ""
    assert "late_change_check" not in _record(transcript)


def test_waiting_mode_runs_no_extra_parse(
    transcript: str, result_path: Path, config: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(pa.NOWAIT_ENV)
    _turn(transcript, result_path)
    config.write_text(BROKEN, encoding="utf-8")
    assert pp.late_change_block(transcript) == ""


def test_a_running_plan_is_not_waited_for_at_stop(transcript: str, result_path: Path, config: Path) -> None:
    _turn(transcript, result_path, status=pp.RUNNING)
    config.write_text(BROKEN, encoding="utf-8")
    assert pp.late_change_block(transcript) == ""
