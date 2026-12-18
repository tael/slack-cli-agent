"""MessageKind: decides in one place how a Slack message is treated.

A message with subtype file_share must count as a human message everywhere. If catch-up, extra-speech
collection or history drops any subtype, a request sent with an attachment is lost when it arrives
during a restart.
"""

from __future__ import annotations

from slack_cli_agent.slack.message_kind import MessageKind


class TestWordsGivenByPerson:
    def test_without_subtype_it_is_human_speech(self) -> None:
        assert MessageKind().is_human({"user": "U1", "text": "안녕"})

    def test_speech_with_file_attached_is_also_human_speech(self) -> None:
        """Slack sets a subtype when a file is attached; filtering on it would lose the request."""
        assert MessageKind().is_human({"user": "U1", "subtype": "file_share", "text": "이거 봐줘"})

    def test_channel_join_notification_is_not_human_speech(self) -> None:
        assert not MessageKind().is_human({"user": "U1", "subtype": "channel_join"})

    def test_words_posted_by_bot_are_not_human_words(self) -> None:
        assert not MessageKind().is_human({"bot_id": "B1", "text": "답변"})

    def test_file_posted_by_bot_is_not_human_words(self) -> None:
        assert not MessageKind().is_human({"bot_id": "B1", "subtype": "file_share"})


class TestWordsToPutInRecord:
    """History includes bot replies; keeping only human messages breaks the context."""

    def test_adds_human_words(self) -> None:
        assert MessageKind().is_transcribable({"user": "U1", "text": "안녕"})

    def test_adds_bot_words(self) -> None:
        assert MessageKind().is_transcribable({"bot_id": "B1", "text": "답변"})

    def test_includes_human_speech_with_file_attached(self) -> None:
        assert MessageKind().is_transcribable({"user": "U1", "subtype": "file_share", "text": "이거"})

    def test_channel_join_notification_is_not_included(self) -> None:
        assert not MessageKind().is_transcribable({"user": "U1", "subtype": "channel_join"})


class TestAcceptedSubtypeCanBeChanged:
    def test_when_given_a_list_it_uses_that(self) -> None:
        kind = MessageKind(human_subtypes=frozenset({"file_share", "thread_broadcast"}))
        assert kind.is_human({"user": "U1", "subtype": "thread_broadcast"})

    def test_filters_out_if_not_in_default_list(self) -> None:
        assert not MessageKind().is_human({"user": "U1", "subtype": "message_changed"})


class TestAcceptedSubtypeListIsSingleSet:
    """message_kind and guard/mentions must accept the same subtypes (file_share and thread_broadcast)."""

    def test_thread_reply_also_sent_to_channel_is_human_speech(self) -> None:
        assert MessageKind().is_human(
            {"user": "U1", "subtype": "thread_broadcast", "thread_ts": "1.0", "text": "이것도"}
        )

    def test_uses_the_same_constant_as_the_naming_verdict(self) -> None:
        from slack_cli_agent.guard import mentions
        from slack_cli_agent.slack import message_kind

        assert vars(mentions)["HUMAN_SUBTYPES"] is message_kind.HUMAN_SUBTYPES

    def test_it_is_the_same_list_as_mamechi(self) -> None:
        from slack_cli_agent.slack.message_kind import HUMAN_SUBTYPES

        assert frozenset({"file_share", "thread_broadcast"}) == HUMAN_SUBTYPES
