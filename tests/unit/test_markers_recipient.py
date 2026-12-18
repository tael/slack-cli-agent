"""Parsing of `[[RECIPIENT:...]]` markers and removal of undeclared `[[...]]`
marker lines. Mention enforcement lives in guard/mentions.py, not here.
"""

from __future__ import annotations

import pytest

from slack_cli_agent.core.markers import (
    Recipient,
    RecipientResolution,
    resolve_recipient,
    search_tail_tag,
    strip_unknown_tags,
    take_recipient_tag,
)


class TestTakeRecipientTag:

    def test_classifies_after_stripping_owner_marker(self) -> None:
        text, recipient = take_recipient_tag("보고 드립니다.\n[[RECIPIENT:OWNER]]")
        assert text == "보고 드립니다."
        assert recipient == Recipient(kind="owner")

    def test_classifies_after_stripping_asker_marker(self) -> None:
        text, recipient = take_recipient_tag("네, 맞습니다.\n[[RECIPIENT:ASKER]]")
        assert text == "네, 맞습니다."
        assert recipient == Recipient(kind="asker")

    def test_bot_marker_carries_bot_id(self) -> None:
        text, recipient = take_recipient_tag("검토 부탁한다.\n[[RECIPIENT:BOT:U0EXAMPLE02]]")
        assert text == "검토 부탁한다."
        assert recipient == Recipient(kind="bot", bot_id="U0EXAMPLE02")

    def test_unchanged_when_there_is_no_marker(self) -> None:
        text, recipient = take_recipient_tag("그냥 답변입니다")
        assert text == "그냥 답변입니다"
        assert recipient is None

    def test_empty_string_is_as_is(self) -> None:
        text, recipient = take_recipient_tag("")
        assert text == ""
        assert recipient is None

    def test_a_mention_in_the_middle_of_a_sentence_is_not_seen_as_a_marker(self) -> None:
        text, recipient = take_recipient_tag("[[RECIPIENT:OWNER]] 표식은 이렇게 쓴다.")
        assert recipient is None
        assert text == "[[RECIPIENT:OWNER]] 표식은 이렇게 쓴다."

    def test_an_undefined_value_is_not_seen_as_a_marker(self) -> None:
        text, recipient = take_recipient_tag("답변입니다.\n[[RECIPIENT:FOO]]")
        assert recipient is None
        assert text == "답변입니다.\n[[RECIPIENT:FOO]]"

    def test_a_following_other_marker_is_put_back_on(self) -> None:
        """A later stage needs the NOWATCH/ASK lines, so marker lines after RECIPIENT are
        left in place.
        """
        text, recipient = take_recipient_tag(
            "정리해 드렸습니다.\n[[RECIPIENT:OWNER]]\n[[NOWATCH]]"
        )
        assert recipient == Recipient(kind="owner")
        assert text == "정리해 드렸습니다.\n[[NOWATCH]]"


class TestResolveRecipient:

    def test_default_value_does_not_block(self) -> None:
        resolution = resolve_recipient("표식 없는 답변입니다")
        assert resolution == RecipientResolution(
            text="표식 없는 답변입니다", recipient=None, blocked=False
        )

    def test_blocks_an_unmarked_answer_when_the_flag_is_on(self) -> None:
        resolution = resolve_recipient("표식 없는 답변입니다", require_recipient=True)
        assert resolution.recipient is None
        assert resolution.blocked is True

    def test_does_not_block_when_the_marker_is_present_even_with_the_flag_on(self) -> None:
        resolution = resolve_recipient(
            "확인 부탁드립니다.\n[[RECIPIENT:OWNER]]", require_recipient=True
        )
        assert resolution.recipient == Recipient(kind="owner")
        assert resolution.blocked is False
        assert resolution.text == "확인 부탁드립니다."

    def test_classifies_normally_when_the_flag_is_off_even_with_the_marker(self) -> None:
        resolution = resolve_recipient("고마워요.\n[[RECIPIENT:ASKER]]")
        assert resolution.recipient == Recipient(kind="asker")
        assert resolution.blocked is False


class TestStripUnknownTags:
    """Known markers (ASK/NOWATCH/WATCH/RECIPIENT/silence) are handled by their own
    take_*_tag; only standalone unknown `[[...]]` lines are removed and logged.
    """

    def test_it_removes_an_undeclared_marker_standing_alone_on_a_line_and_records_it(self) -> None:
        text, dropped = strip_unknown_tags("답변입니다.\n[[테스트]]")
        assert text == "답변입니다."
        assert dropped == ["unknown:[[테스트]]"]

    def test_unchanged_when_there_is_no_marker(self) -> None:
        text, dropped = strip_unknown_tags("그냥 답변입니다")
        assert text == "그냥 답변입니다"
        assert dropped == []

    def test_empty_string_is_as_is(self) -> None:
        text, dropped = strip_unknown_tags("")
        assert text == ""
        assert dropped == []

    def test_known_marker_is_not_touched(self) -> None:
        body = (
            "본문입니다.\n"
            "[[ASK]]\n"
            "[[NOWATCH]]\n"
            "[[WATCH: 나중에 확인할 대상]]\n"
            "[[RECIPIENT:OWNER]]\n"
            "[[침묵]]"
        )
        text, dropped = strip_unknown_tags(body)
        assert text == body
        assert dropped == []

    def test_a_bracket_in_the_middle_of_a_sentence_is_not_touched(self) -> None:
        text, dropped = strip_unknown_tags("본문에 [[테스트]] 라는 말이 섞여 있다.")
        assert text == "본문에 [[테스트]] 라는 말이 섞여 있다."
        assert dropped == []

    def test_example_in_code_block_is_left_alone(self) -> None:
        body = "표식 예시입니다.\n```\n[[테스트]]\n```"
        text, dropped = strip_unknown_tags(body)
        assert text == body
        assert dropped == []

    def test_records_each_undeclared_marker_across_multiple_lines(self) -> None:
        text, dropped = strip_unknown_tags("[[하나]]\n본문\n[[둘]]")
        assert text == "본문"
        assert dropped == ["unknown:[[하나]]", "unknown:[[둘]]"]


class TestSingleBracketInWatchDescription:
    def test_recipient_before_watch_with_single_bracket(self):
        text = "본문\n[[RECIPIENT:OWNER]]\n[[WATCH: [배포] PR 확인]]"
        clean, recipient = take_recipient_tag(text)
        assert recipient is not None and recipient.kind == "owner"
        assert clean == "본문\n[[WATCH: [배포] PR 확인]]"

    def test_recipient_after_watch_with_single_bracket(self):
        text = "본문\n[[WATCH: [배포] PR 확인]]\n[[RECIPIENT:OWNER]]"
        clean, recipient = take_recipient_tag(text)
        assert recipient is not None and recipient.kind == "owner"
        assert clean == "본문\n[[WATCH: [배포] PR 확인]]"

    def test_figurative_splits_watch_with_single_bracket_from_main(self):
        from slack_cli_agent.guard import figurative

        main, tail = figurative.prepare("본문\n[[WATCH: [배포] PR 확인]]\n[[RECIPIENT:OWNER]]")[:2]
        assert main == "본문"
        assert "[[WATCH: [배포] PR 확인]]" in tail


class TestMarkerLeftovers:
    def test_numbered_list_watch_is_an_example_not_a_registration(self):
        from slack_cli_agent.guard.base import GuardContext
        from slack_cli_agent.guard.watch import WatchPromiseGuard

        result = WatchPromiseGuard().apply("태그 예시:\n1. [[WATCH: 배포 확인]]", GuardContext())
        assert "watch_desc" not in (result.detail or {})
        assert "1. [[WATCH: 배포 확인]]" in result.body

    def test_inline_bold_watch_is_registered_without_leftover_stars(self):
        from slack_cli_agent.guard.watch import WATCH_RE

        text = "본문 끝 **[[WATCH: 확인]]**"
        m = search_tail_tag(WATCH_RE, text)
        assert m is not None and m.group("desc").strip() == "확인"
        assert text[: m.start()].rstrip() == "본문 끝"

    def test_strip_control_tags_drops_inline_bold_wrapper(self):
        from slack_cli_agent.core.markers import strip_control_tags

        assert strip_control_tags("본문 끝 **[[WATCH: 확인]]**") == ("본문 끝", ["[[WATCH: 확인]]"])

    @pytest.mark.parametrize("bullet", ["*", "-", "+"])
    def test_bullet_recipient_leaves_no_bullet_mark(self, bullet):
        clean, recipient = take_recipient_tag(f"본문\n{bullet} [[RECIPIENT:OWNER]]")
        assert recipient is not None and recipient.kind == "owner"
        assert clean == "본문"
