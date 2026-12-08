"""Wording for silence re-runs."""

from __future__ import annotations

import pytest

from slack_cli_agent.core.pipeline import MENTIONED_SILENCE_NOTE, OWNER_TOP_LEVEL_SILENCE_NOTE


@pytest.mark.parametrize("note", [OWNER_TOP_LEVEL_SILENCE_NOTE, MENTIONED_SILENCE_NOTE])
def test_rerun_phrase_says_earlier_draft_was_not_posted(note: str) -> None:
    assert "이 턴에서 앞서 쓴 텍스트가 있다면 그것은 게시되지 않았다" in note
    assert "필요한 내용이면 지금 최종 답으로 다시 내고, 이미 한 일로 보고하지 않는다" in note
    assert "앞서 쓴 초안은 게시되지 않았다" not in note
