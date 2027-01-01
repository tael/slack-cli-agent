"""A script that ends before its workers return still hands their reports to the main."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.engine.guard_hooks import guard_hook_settings
from slack_cli_agent.guard.posttool import lost_worker_report
from slack_cli_agent.prompt.flow_sections import FLOW_MAIN_DIRECT_LINES

SCRIPT = "toolu_script"
LEFT_BEHIND = (
    "⚠ 2 tool call(s) were still running when the script ended. They have since finished or moved to the "
    "background, where they may still be running, but the script ended before their results came: Agent ×2. "
    "Do not make them again. Add 'await' next time."
)


def _worker(tmp_path: Path, name: str, report: str | None, script: str = SCRIPT) -> Path:
    folder = tmp_path / "s" / "subagents"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"agent-{name}.meta.json").write_text(
        json.dumps({"description": f"{name} 구현", "enclosingToolUseId": script}), encoding="utf-8")
    rows: list[dict[str, Any]] = [
        {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "먼저 읽는다"}]}},
        {"type": "assistant", "message": {"id": "m2", "content": [{"type": "tool_use", "id": "t", "name": "Bash"}]}},
    ]
    if report is not None:
        rows.append({"type": "assistant", "message": {"id": "m3", "content": [{"type": "text", "text": report}]}})
    path = folder / f"agent-{name}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return path


def _data(tmp_path: Path, stderr: str = LEFT_BEHIND) -> dict[str, Any]:
    return {
        "tool_name": "REPL", "tool_use_id": SCRIPT, "transcript_path": str(tmp_path / "s.jsonl"),
        "tool_response": {"code": "", "stdout": "", "stderr": stderr, "result": ""},
    }


def test_the_reports_of_workers_left_behind_reach_the_main(tmp_path: Path) -> None:
    _worker(tmp_path, "server", "서버는 컴파일하지 못함")
    _worker(tmp_path, "app", "앱 시험 146건 통과")
    _worker(tmp_path, "earlier", "앞 스크립트의 보고", script="toolu_other")

    text = lost_worker_report.context_for(_data(tmp_path))

    assert "서버는 컴파일하지 못함" in text and "앱 시험 146건 통과" in text
    assert "앞 스크립트의 보고" not in text and "먼저 읽는다" not in text


def test_a_worker_without_a_final_report_is_named_by_its_record(tmp_path: Path) -> None:
    path = _worker(tmp_path, "server", None)

    text = lost_worker_report.context_for(_data(tmp_path))

    assert str(path) in text and "먼저 읽는다" not in text


def test_a_long_report_is_cut_and_names_its_record(tmp_path: Path) -> None:
    path = _worker(tmp_path, "server", "가" * (lost_worker_report.MAX_REPORT_CHARS + 1))

    text = lost_worker_report.context_for(_data(tmp_path))

    assert "가" * lost_worker_report.MAX_REPORT_CHARS in text
    assert "가" * (lost_worker_report.MAX_REPORT_CHARS + 1) not in text and str(path) in text


@pytest.mark.parametrize("stderr", ["", LEFT_BEHIND.replace("Agent ×2", "Bash")])
def test_a_script_that_left_no_worker_behind_gets_nothing(tmp_path: Path, stderr: str) -> None:
    _worker(tmp_path, "server", "이미 받은 보고")

    assert lost_worker_report.context_for(_data(tmp_path, stderr)) == ""


def test_the_hook_prints_the_report_and_survives_bad_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _worker(tmp_path, "server", "서버 보고")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_data(tmp_path))))
    assert lost_worker_report.main() == 0
    assert "서버 보고" in json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]

    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert lost_worker_report.main() == 0
    assert capsys.readouterr().out == ""


def test_the_hook_runs_only_after_a_script() -> None:
    matchers = [
        group["matcher"] for group in guard_hook_settings()["hooks"]["PostToolUse"] for hook in group["hooks"]
        if str(lost_worker_report.HOOK_SCRIPT) in hook["command"]
    ]
    assert matchers == ["REPL"]


def test_the_single_loop_note_says_a_script_waits_for_its_workers() -> None:
    line = next(line for line in FLOW_MAIN_DIRECT_LINES.splitlines() if "REPL" in line)
    assert "await" in line and "백그라운드로 남지 않는다" in line
