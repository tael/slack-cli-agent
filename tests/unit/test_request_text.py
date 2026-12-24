"""guard/request_text: the current utterance and the heavy-work words."""

from __future__ import annotations

import pytest

from slack_cli_agent.guard.request_text import asks_heavy_work, current_request

PROMPT = (
    "[04:23 Pickle ts=1.2 답글 22] prestart 훅 원인 설계 배포 PR 삭제\n"
    "[18:28 가 -> 나]\n이전 말 구현해줘\n\n"
    "[18:28:49 가 <@U1> -> 나]\n채널 설정 보여줘"
)


def test_history_before_the_last_head_is_dropped() -> None:
    assert current_request(PROMPT) == "채널 설정 보여줘"
    assert current_request("head 없는 문장") == "head 없는 문장"
    assert asks_heavy_work(PROMPT) and not asks_heavy_work(current_request(PROMPT))


@pytest.mark.parametrize("text", ["이 장애 원인 확인해줘", "1. 로그 보고 2. 알려줘", "PR 올려줘"])
def test_heavy_words_and_numbered_asks(text: str) -> None:
    assert asks_heavy_work(text)


@pytest.mark.parametrize("text", ["", "prestart 훅 확인해줘", "pre-push 훅 확인해줘", "1. 로그 보고"])
def test_a_latin_substring_or_one_number_is_not_heavy(text: str) -> None:
    assert not asks_heavy_work(text)
