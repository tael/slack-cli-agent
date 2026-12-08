"""Recipient tag helpers: pick_recipient_tag and missing_recipient_prompt."""

from __future__ import annotations

from slack_cli_agent.core.markers import missing_recipient_prompt, pick_recipient_tag


class TestMarkerSelection:
    def test_returns_that_marker_when_there_is_exactly_one(self) -> None:
        assert pick_recipient_tag("확인했습니다.\n[[RECIPIENT:OWNER]]") == "[[RECIPIENT:OWNER]]"

    def test_bot_marker_also_returned_with_id(self) -> None:
        assert pick_recipient_tag("검토했습니다.\n[[RECIPIENT:BOT:U123ABC]]") == (
            "[[RECIPIENT:BOT:U123ABC]]"
        )

    def test_none_when_there_is_no_marker(self) -> None:
        assert pick_recipient_tag("그냥 평범한 답변입니다.") is None

    def test_empty_input_is_also_none(self) -> None:
        assert pick_recipient_tag("") is None
        assert pick_recipient_tag(None) is None  # type: ignore[arg-type]

    def test_none_if_two_different_markers(self) -> None:
        text = "앞줄 [[RECIPIENT:OWNER]]\n뒷줄 [[RECIPIENT:ASKER]]"
        assert pick_recipient_tag(text) is None

    def test_two_identical_markers_return_that_marker(self) -> None:
        text = "[[RECIPIENT:ASKER]] 그리고 또 [[RECIPIENT:ASKER]]"
        assert pick_recipient_tag(text) == "[[RECIPIENT:ASKER]]"


class TestRerequestInstruction:
    def test_marker_guides_the_three_choices(self) -> None:
        prompt = missing_recipient_prompt()
        assert "[[RECIPIENT:ASKER]]" in prompt
        assert "[[RECIPIENT:OWNER]]" in prompt
        assert "RECIPIENT:BOT" in prompt

    def test_tells_not_to_rewrite_the_body(self) -> None:
        # A rerun receives only the marker; if the body changed, the previous turn's send could repeat.
        prompt = missing_recipient_prompt()
        assert "본문" in prompt

    def test_organization_pinned_values_are_not_included(self) -> None:
        prompt = missing_recipient_prompt()
        assert "오너" not in prompt
