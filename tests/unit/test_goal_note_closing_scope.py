from __future__ import annotations

from pathlib import Path

import slack_cli_agent

GOAL_NOTE = Path(slack_cli_agent.__file__).parent / "assets" / "prompts" / "goal_note.md"


def test_status_first_line_is_scoped_to_work_reports() -> None:
    text = GOAL_NOTE.read_text(encoding="utf-8")
    scope = text.index("보고할 때만 쓴다")
    status_rule = text.index('끝났으면 "종결"')
    assert scope < status_rule


def test_answers_to_questions_are_told_not_to_open_with_closing_word() -> None:
    text = GOAL_NOTE.read_text(encoding="utf-8")
    assert "답 자체로 시작한다" in text
    assert "감시와 승인 대기가 해제된다" in text
