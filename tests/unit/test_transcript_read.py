"""Separates a lookup failure from having nothing to forward.

thread_transcript returns an empty string for both; callers that need the
distinction use read_thread.
"""

from __future__ import annotations

from typing import Any, ClassVar

from identity_support import fake_identity

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.observability.notices import NoticeCatalog
from slack_cli_agent.slack.transcript import TranscriptBuilder


class 대역클라이언트:
    def __init__(self, messages: list[dict[str, Any]] | None = None, *, 터진다: bool = False) -> None:
        self._messages = messages or []
        self._터진다 = 터진다

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        if self._터진다:
            raise RuntimeError("슬랙 조회 실패")
        return {"messages": self._messages}

    def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        return self.conversations_replies(**kwargs)


def 만들기(client: 대역클라이언트) -> TranscriptBuilder:
    return TranscriptBuilder(
        client,
        RuntimeSettings(),
        NoticeCatalog(),
        name_resolver=lambda uid: {"U1": "김철수"}.get(uid, ""),
        identity=fake_identity(),
        bot_display_name="테스트봇",
    )


class Test조회결과구분:
    def test_조회가_실패하면_read_ok_가_거짓이다(self) -> None:
        read = 만들기(대역클라이언트(터진다=True)).read_thread("C1", "1700000000.000001", None)
        assert read.body == ""
        assert read.read_ok is False

    def test_옮길_메시지가_없어도_조회는_성공이다(self) -> None:
        read = 만들기(대역클라이언트([])).read_thread("C1", "1700000000.000001", None)
        assert read.body == ""
        assert read.read_ok is True

    def test_제외_규칙으로_다_빠져도_조회는_성공이다(self) -> None:
        """Lookup succeeded; only text to put in the record is missing."""
        messages = [{"ts": "1700000000.000001", "user": "U1", "text": "   "}]
        read = 만들기(대역클라이언트(messages)).read_thread("C1", "1700000000.000001", None)
        assert read.body == ""
        assert read.read_ok is True

    def test_읽은_본문은_read_ok_와_함께_온다(self) -> None:
        messages = [{"ts": "1700000000.000001", "user": "U1", "text": "안녕하세요"}]
        read = 만들기(대역클라이언트(messages)).read_thread("C1", "1700000000.000001", None)
        assert "안녕하세요" in read.body
        assert read.read_ok is True

    def test_thread_transcript_는_같은_본문을_그대로_낸다(self) -> None:
        messages = [{"ts": "1700000000.000001", "user": "U1", "text": "안녕하세요"}]
        builder = 만들기(대역클라이언트(messages))
        assert builder.thread_transcript("C1", "1700000000.000001", None) == builder.read_thread(
            "C1", "1700000000.000001", None
        ).body


class Test재개턴_자기답제외:
    """A resumed session already holds its own replies; rereading would insert them
    twice.
    """

    MESSAGES: ClassVar[list[dict[str, str]]] = [
        {"ts": "1700000001.000001", "user": "U_BOT", "bot_id": "B_BOT", "text": "앞 턴 답"},
        {"ts": "1700000002.000001", "user": "U1", "text": "사람이 그사이 쓴 말"},
    ]

    def test_exclude_self_면_자기_답만_빠진다(self) -> None:
        body = 만들기(대역클라이언트(self.MESSAGES)).thread_transcript(
            "C1", "1700000000.000001", None, exclude_self=True)
        assert "앞 턴 답" not in body
        assert "사람이 그사이 쓴 말" in body

    def test_기본값은_자기_답도_넣는다(self) -> None:
        body = 만들기(대역클라이언트(self.MESSAGES)).thread_transcript("C1", "1700000000.000001", None)
        assert "앞 턴 답" in body
