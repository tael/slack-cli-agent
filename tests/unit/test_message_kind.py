"""MessageKind: decides in one place how a Slack message is treated.

A message with subtype file_share must count as a human message everywhere. If catch-up, extra-speech
collection or history drops any subtype, a request sent with an attachment is lost when it arrives
during a restart.
"""

from __future__ import annotations

from slack_cli_agent.slack.message_kind import MessageKind


class Test사람이건넨말:
    def test_subtype_이_없으면_사람_말이다(self) -> None:
        assert MessageKind().is_human({"user": "U1", "text": "안녕"})

    def test_파일을_붙인_말도_사람_말이다(self) -> None:
        """Slack sets a subtype when a file is attached; filtering on it would lose the request."""
        assert MessageKind().is_human({"user": "U1", "subtype": "file_share", "text": "이거 봐줘"})

    def test_채널_참여_알림은_사람_말이_아니다(self) -> None:
        assert not MessageKind().is_human({"user": "U1", "subtype": "channel_join"})

    def test_봇이_올린_말은_사람_말이_아니다(self) -> None:
        assert not MessageKind().is_human({"bot_id": "B1", "text": "답변"})

    def test_봇이_올린_파일도_사람_말이_아니다(self) -> None:
        assert not MessageKind().is_human({"bot_id": "B1", "subtype": "file_share"})


class Test기록에넣을말:
    """History includes bot replies; keeping only human messages breaks the context."""

    def test_사람_말을_넣는다(self) -> None:
        assert MessageKind().is_transcribable({"user": "U1", "text": "안녕"})

    def test_봇_말을_넣는다(self) -> None:
        assert MessageKind().is_transcribable({"bot_id": "B1", "text": "답변"})

    def test_파일을_붙인_사람_말을_넣는다(self) -> None:
        assert MessageKind().is_transcribable({"user": "U1", "subtype": "file_share", "text": "이거"})

    def test_채널_참여_알림은_안_넣는다(self) -> None:
        assert not MessageKind().is_transcribable({"user": "U1", "subtype": "channel_join"})


class Test받아들이는_subtype을_바꿀_수_있다:
    def test_목록을_주면_그것을_쓴다(self) -> None:
        kind = MessageKind(human_subtypes=frozenset({"file_share", "thread_broadcast"}))
        assert kind.is_human({"user": "U1", "subtype": "thread_broadcast"})

    def test_기본_목록에_없으면_거른다(self) -> None:
        assert not MessageKind().is_human({"user": "U1", "subtype": "message_changed"})


class Test받아들이는_subtype_목록은_한_벌이다:
    """message_kind and guard/mentions must accept the same subtypes (file_share and thread_broadcast)."""

    def test_채널에도_보낸_스레드_답글은_사람_말이다(self) -> None:
        assert MessageKind().is_human(
            {"user": "U1", "subtype": "thread_broadcast", "thread_ts": "1.0", "text": "이것도"}
        )

    def test_호명_판정과_같은_상수를_쓴다(self) -> None:
        from slack_cli_agent.guard import mentions
        from slack_cli_agent.slack import message_kind

        assert mentions.HUMAN_SUBTYPES is message_kind.HUMAN_SUBTYPES

    def test_마메치와_같은_목록이다(self) -> None:
        from slack_cli_agent.slack.message_kind import HUMAN_SUBTYPES

        assert frozenset({"file_share", "thread_broadcast"}) == HUMAN_SUBTYPES
