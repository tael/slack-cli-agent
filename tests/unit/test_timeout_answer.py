"""timeout_answer: the text a turn gives when the time limit cut it off."""

from __future__ import annotations

from slack_cli_agent.core.timeout_answer import PROGRESS_NONE, timeout_answer
from slack_cli_agent.engine.turn_progress import TurnProgress


def test_the_answer_is_never_empty() -> None:
    assert timeout_answer(None, None, "").strip()
    assert timeout_answer(900, None, "") == "900초 상한에 걸려 끊김.\n" + PROGRESS_NONE


def test_the_resume_note_ends_the_answer() -> None:
    progress = TurnProgress(last_text="", tool_counts=(("Read", 2),), tool_errors=0)
    assert timeout_answer(30, progress, "이어감") == "30초 상한에 걸려 끊김.\n끝낸 도구 호출 : Read 2\n이어감"
