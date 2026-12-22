"""query_route: a one-line concept question takes the fast path."""

from __future__ import annotations

import pytest

from slack_cli_agent.guard import query_route


@pytest.mark.parametrize("text", ["AutoRAG 가 뭐야?", "RAG 와 AutoRAG 차이가 뭔가요", "프롬프트 캐시 개념 알려줘"])
def test_concept_questions_are_fast(text: str) -> None:
    assert query_route.classify(text) == query_route.FAST


@pytest.mark.parametrize(
    "text",
    [
        "",
        "이 스레드 조사해줘?",
        "AutoRAG 원인 뭐야?",
        "https://example.com 이 뭐야?",
        "뭐야?\n그리고 하나 더",
        "AutoRAG 를 구현해줘",
        "뭐야? " + "가" * 130,
    ],
)
def test_other_requests_are_deep(text: str) -> None:
    assert query_route.classify(text) == query_route.DEEP


def test_request_text_drops_channel_history() -> None:
    content = "[10:00 a -> b]\n옛 말\n[10:01 c -> d]\nRAG 가 뭐야?"
    records = [{"type": "user", "message": {"role": "user", "content": content}}]
    assert query_route.request_text(records) == "RAG 가 뭐야?"
