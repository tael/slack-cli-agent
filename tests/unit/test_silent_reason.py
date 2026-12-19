"""Silence reason emoji.

A reason word after the silence marker selects that reason's emoji; unknown or missing reasons keep
zipper_mouth_face. New emojis must count as handled, or restart catchup re-picks silenced messages.
"""

from __future__ import annotations

from slack_sdk.errors import SlackClientError

from slack_cli_agent.prompt.sections import SILENT_REASONS, is_silent, silent_reason
from slack_cli_agent.reliability import catchup
from slack_cli_agent.slack import reactions
from slack_cli_agent.slack.reactions import (
    DONE_EMOJI,
    SILENT_MARK_EMOJI,
    SILENT_REASON_EMOJI,
    USER_STOPPED_REASON,
    ReactionMarker,
    silent_emoji,
)


class FakeClient:
    def __init__(self) -> None:
        self.added: list[tuple[str, str, str]] = []

    def reactions_add(self, *, channel: str, timestamp: str, name: str) -> None:
        self.added.append((channel, timestamp, name))

    def reactions_remove(self, *, channel: str, timestamp: str, name: str) -> None:
        raise SlackClientError("no_reaction")


def test_reads_reason() -> None:
    assert silent_reason("[[침묵]] 감사") == "감사"
    assert silent_reason("[[침묵]] 동의") == "동의"
    assert silent_reason("[[침묵]] 타인\n") == "타인"


def test_blank_value_if_no_reason() -> None:
    assert silent_reason("[[침묵]]") == ""
    assert silent_reason("답변입니다") == ""


def test_is_silence_even_with_reason_attached() -> None:
    assert is_silent("[[침묵]] 마무리")


def test_emoji_per_reason() -> None:
    assert silent_emoji("감사") == "bow"
    assert silent_emoji("동의") == "+1"
    assert silent_emoji("확인") == "ok_hand"
    assert silent_emoji("타인") == "speak_no_evil"
    assert silent_emoji("마무리") == "wave"


def test_an_unknown_reason_gets_the_default_emoji() -> None:
    assert silent_emoji("") == SILENT_MARK_EMOJI
    assert silent_emoji("아무말") == SILENT_MARK_EMOJI


def test_new_emoji_also_counts_as_done() -> None:
    for name in SILENT_REASON_EMOJI.values():
        assert name in DONE_EMOJI
        msg = {"reactions": [{"name": name, "users": ["UBOT"]}]}
        assert catchup.already_handled(msg, "UBOT")


def test_same_emoji_by_human_is_not_done() -> None:
    for name in SILENT_REASON_EMOJI.values():
        msg = {"reactions": [{"name": name, "users": ["UHUMAN"]}]}
        assert not catchup.already_handled(msg, "UBOT")
        assert not catchup.already_handled(msg)


def test_reason_lists_are_same_on_both_sides() -> None:
    assert set(SILENT_REASONS) | {USER_STOPPED_REASON} == set(SILENT_REASON_EMOJI)


def test_reason_attached_silence_mid_body_is_still_silence() -> None:
    assert is_silent("설명입니다.\n\n[[침묵]] 감사")
    assert is_silent("[[RECIPIENT:ASKER]]\n[[침묵]] 마무리")
    assert not is_silent("설명입니다.\n[[침묵]] 표식을 쓰면 된다")


def test_mark_silent_with_a_reason_adds_that_emoji() -> None:
    client = FakeClient()
    ReactionMarker(client).mark_silent("C1", "1.0", reason="동의")
    assert client.added == [("C1", "1.0", "+1")]


def test_mark_silent_without_reason_is_zipper() -> None:
    client = FakeClient()
    ReactionMarker(client).mark_silent("C1", "1.0")
    assert client.added == [("C1", "1.0", reactions.SILENT_MARK_EMOJI)]
