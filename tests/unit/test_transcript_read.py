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


class stub_client:
    def __init__(self, messages: list[dict[str, Any]] | None = None, *, raises: bool = False) -> None:
        self._messages = messages or []
        self._raises = raises

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        if self._raises:
            raise RuntimeError("슬랙 조회 실패")
        return {"messages": self._messages}

    def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        return self.conversations_replies(**kwargs)


def building(client: stub_client) -> TranscriptBuilder:
    return TranscriptBuilder(
        client,
        RuntimeSettings(),
        NoticeCatalog(),
        name_resolver=lambda uid: {"U1": "김철수"}.get(uid, ""),
        identity=fake_identity(),
        bot_display_name="테스트봇",
    )


class TestLookupResultDistinction:
    def test_a_failed_lookup_makes_read_ok_false(self) -> None:
        read = building(stub_client(raises=True)).read_thread("C1", "1700000000.000001", None)
        assert read.body == ""
        assert read.read_ok is False

    def test_lookup_succeeds_even_without_message_to_relocate(self) -> None:
        read = building(stub_client([])).read_thread("C1", "1700000000.000001", None)
        assert read.body == ""
        assert read.read_ok is True

    def test_the_lookup_succeeds_even_if_the_exclusion_rules_remove_everything(self) -> None:
        """Lookup succeeded; only text to put in the record is missing."""
        messages = [{"ts": "1700000000.000001", "user": "U1", "text": "   "}]
        read = building(stub_client(messages)).read_thread("C1", "1700000000.000001", None)
        assert read.body == ""
        assert read.read_ok is True

    def test_body_read_comes_with_read_ok(self) -> None:
        messages = [{"ts": "1700000000.000001", "user": "U1", "text": "안녕하세요"}]
        read = building(stub_client(messages)).read_thread("C1", "1700000000.000001", None)
        assert "안녕하세요" in read.body
        assert read.read_ok is True

    def test_thread_transcript_emits_the_same_body_as_is(self) -> None:
        messages = [{"ts": "1700000000.000001", "user": "U1", "text": "안녕하세요"}]
        builder = building(stub_client(messages))
        assert builder.thread_transcript("C1", "1700000000.000001", None) == builder.read_thread(
            "C1", "1700000000.000001", None
        ).body


class TestResumeTurnExcludesOwnAnswer:
    """A resumed session already holds its own replies; rereading would insert them
    twice.
    """

    MESSAGES: ClassVar[list[dict[str, str]]] = [
        {"ts": "1700000001.000001", "user": "U_BOT", "bot_id": "B_BOT", "text": "앞 턴 답"},
        {"ts": "1700000002.000001", "user": "U1", "text": "사람이 그사이 쓴 말"},
    ]

    def test_exclude_self_drops_only_own_answers(self) -> None:
        body = building(stub_client(self.MESSAGES)).thread_transcript(
            "C1", "1700000000.000001", None, exclude_self=True)
        assert "앞 턴 답" not in body
        assert "사람이 그사이 쓴 말" in body

    def test_default_value_includes_own_reply_too(self) -> None:
        body = building(stub_client(self.MESSAGES)).thread_transcript("C1", "1700000000.000001", None)
        assert "앞 턴 답" in body
