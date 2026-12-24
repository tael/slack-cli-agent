"""guard/prompt_start: the lines a request gets beside it."""

from __future__ import annotations

import io
import json
import runpy
from pathlib import Path

import pytest

from slack_cli_agent.guard import pending_ledger, prompt_start, short_call

OLD_PATH = prompt_start.HOOK_SCRIPT.with_name("plan_start.py")


@pytest.fixture
def payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pending_ledger.write(tmp_path, "s1", ("링크 정리",))
    monkeypatch.setenv("TURN_TIER", "owner")
    monkeypatch.setenv("FINISH_HOOK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv(short_call.SHORT_CALL_ENV, short_call.FEEDBACK)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "s1", "cwd": str(tmp_path)})))


def _context(capsys: pytest.CaptureFixture[str]) -> str:
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["hookEventName"] == "UserPromptSubmit"
    return str(out["additionalContext"])


@pytest.mark.usefixtures("payload")
def test_open_items_and_the_feedback_note_are_joined(capsys: pytest.CaptureFixture[str]) -> None:
    assert prompt_start.main([]) == 0
    text = _context(capsys)
    assert "링크 정리" in text and short_call.FEEDBACK_CONTEXT in text


@pytest.mark.usefixtures("payload")
def test_one_part_failing_leaves_the_other(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(_data: object) -> str:
        raise RuntimeError

    monkeypatch.setattr(pending_ledger, "prompt_context", broken)
    assert prompt_start.main([]) == 0
    assert _context(capsys) == short_call.FEEDBACK_CONTEXT


def test_broken_input_is_silent(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("{"))
    assert prompt_start.main([]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.usefixtures("payload")
def test_the_old_path_runs_the_same_hook(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as done:
        runpy.run_path(str(OLD_PATH), run_name="__main__")
    assert done.value.code == 0
    assert "링크 정리" in _context(capsys)
