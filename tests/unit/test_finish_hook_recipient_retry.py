from __future__ import annotations

from typing import Any

from slack_cli_agent.core.markers import missing_recipient_prompt
from slack_cli_agent.guard.finish_hook import _is_recipient_retry_turn


def _user(text: str, meta: bool = False) -> dict:
    row: dict[str, Any] = {"type": "user", "message": {"role": "user", "content": text}}
    if meta:
        row["isMeta"] = True
    return row


def _assistant(text: str) -> dict:
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def test_still_sees_as_retry_turn_even_if_hook_feedback_and_prompting_wedge_in_after_retry_instruction() -> None:
    rows = [
        _user("원래 질문"), _assistant("답"),
        _user(missing_recipient_prompt()), _assistant("답\n[[RECIPIENT:ASKER]]"),
        _user("Stop hook feedback:\n다음 문장은 근거가 없다", meta=True),
        _user("[Your previous response had no visible output.]", meta=True),
    ]
    assert _is_recipient_retry_turn(rows)


def test_normal_turn_is_not_a_retry_turn() -> None:
    rows = [_user(missing_recipient_prompt()), _assistant("답"), _user("재발방지."), _assistant("고쳤습니다")]
    assert not _is_recipient_retry_turn(rows)
