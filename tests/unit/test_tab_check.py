"""An answer that points to a tab left open carries the turn's check of that tab, or says there was none."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slack_cli_agent.core.tab_check import with_tab_check

BEGIN = 1_800_000_000.0
ASK = "할 일 : 어사이드에 열어 둔 탭에서 로그인."
SHOWN = 'TAB_SHOWN {"url": "https://a.example/login", "title": "로그인", "shot": ""}'


def _transcript(root: Path, command: str, result: str, after: float = 5) -> Path:
    at = datetime.fromtimestamp(BEGIN + after, UTC).isoformat()
    rows = (
        {"timestamp": at, "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}}]}},
        {"timestamp": at, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": result}]}]}},
    )
    path = root / "s.jsonl"
    path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    return path


@pytest.mark.parametrize(("command", "result", "after", "answer", "note"), [
    ("aside_tab.py https://a.example/login", SHOWN, 5, ASK, "어사이드 화면에 표시됨 · 로그인 · https://a.example/login"),
    ("aside_tab.py https://a.example/login", SHOWN, -60, ASK, "확인 기록 없음"),
    ("aside_tab.py https://a.example", "TAB_NOT_SHOWN screen locked", 5, ASK, "확인 기록 없음"),
    ("$B snapshot", "ok", 5, ASK, "확인 기록 없음"),
    ("$B snapshot", "ok", 5, "브라우저에 열어 둔 탭에서 로그인.", "봇 브라우저에서 열린 것을 확인함"),
    ("ls", "", 5, f"{ASK} https://a.example", "위 링크로 열면 됨"),
])
def test_the_answer_ends_with_the_check_of_its_tab(
    tmp_path: Path, command: str, result: str, after: float, answer: str, note: str,
) -> None:
    path = _transcript(tmp_path, command, result, after)
    posted = with_tab_check(answer, lambda: path, BEGIN)
    assert posted.startswith(answer)
    assert "탭 확인 : " in posted and note in posted


def test_other_answers_and_engines_without_a_transcript_are_left_alone(tmp_path: Path) -> None:
    def gone() -> Path:
        raise OSError("gone")

    # The first answer names no tab, so the lookup that raises is never made for it.
    assert with_tab_check("로그인 화면을 고쳤음", gone, BEGIN) == "로그인 화면을 고쳤음"
    assert with_tab_check(ASK, gone, BEGIN) == ASK
    assert with_tab_check(ASK, lambda: None, BEGIN) == ASK
    assert with_tab_check(ASK, lambda: tmp_path / "none.jsonl", BEGIN) == ASK
