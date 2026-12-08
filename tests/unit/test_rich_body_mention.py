"""Mention detection inside rich bodies (blocks).

A markdown-block post keeps only a notification preview in text; mentions live in blocks as user elements.
Slack sends no app_mention when the preview lacks the mention, so message events must be scanned for blocks.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from identity_support import fake_identity

from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.guard.mentions import PeerExchangeLimiter
from slack_cli_agent.slack.blocks import block_text, event_body
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.listener import EventListener


class _Client:
    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        return {"messages": []}

    def bots_info(self, **kwargs: Any) -> dict[str, Any]:
        return {"bot": {"user_id": "U_PEER"}}


def _listener(**kwargs: Any) -> EventListener:
    return EventListener(
        _Client(), ChannelRegistry(Path("/nonexistent.json")), ResponseGate(),
        identity=fake_identity(), **kwargs,
    )


def _rich(*elements: dict[str, Any]) -> list[dict[str, Any]]:
    return [{
        "type": "rich_text",
        "elements": [{"type": "rich_text_section", "elements": list(elements)}],
    }]


_USER_SELF = {"type": "user", "user_id": "U_BOT"}


class TestBlockPlaintextConversion:
    def test_converts_a_user_element_into_a_mention_string(self) -> None:
        blocks = _rich({"type": "text", "text": "검토 "}, _USER_SELF)
        assert "<@U_BOT>" in event_body({"blocks": blocks})

    def test_also_finds_mentions_inside_section_fields(self) -> None:
        block = {
            "type": "section",
            "fields": [{"type": "mrkdwn", "text": "담당 <@U_BOT>"}],
        }
        assert "<@U_BOT>" in block_text(block)

    def test_mentions_inside_nested_lists_and_quotes_are_also_found(self) -> None:
        blocks = [{
            "type": "rich_text",
            "elements": [{
                "type": "rich_text_list",
                "elements": [{
                    "type": "rich_text_section",
                    "elements": [{"type": "text", "text": "항목 "}, _USER_SELF],
                }],
            }],
        }]
        assert "<@U_BOT>" in event_body({"blocks": blocks})

    def test_finds_mentions_inside_table_rows(self) -> None:
        block = {"type": "table", "rows": [[{"type": "rich_text", "elements": [
            {"type": "rich_text_section", "elements": [_USER_SELF]}]}]]}
        assert "<@U_BOT>" in block_text(block)

    def test_without_blocks_uses_text(self) -> None:
        assert event_body({"text": "미리보기"}) == "미리보기"

    def test_ignores_odd_node(self) -> None:
        assert block_text([None, 3, "x", {"type": "divider"}]) == ""


class TestMessageEventBlocksMentionIntake:
    def test_accepts_if_bot_calls_me_only_via_blocks(self) -> None:
        event = {
            "type": "message", "channel": "C1", "bot_id": "B_PEER", "ts": "2.0",
            "thread_ts": "1.0", "text": "검토 요청드립니다",
            "blocks": _rich({"type": "text", "text": "검토 요청 "}, _USER_SELF),
        }
        ctx = _listener().from_message(event)
        assert ctx is not None
        assert ctx.unaddressed is False
        assert ctx.user == "U_PEER"
        assert ctx.thread_ts == "1.0"

    def test_accepts_if_human_calls_me_only_via_blocks(self) -> None:
        event = {
            "type": "message", "channel": "C1", "user": "U1", "ts": "2.0",
            "text": "봐주세요", "blocks": _rich(_USER_SELF),
        }
        ctx = _listener().from_message(event)
        assert ctx is not None
        assert ctx.unaddressed is False

    def test_leaves_it_to_app_mention_when_text_also_has_a_mention(self) -> None:
        event = {
            "type": "message", "channel": "C1", "bot_id": "B_PEER", "ts": "2.0",
            "thread_ts": "1.0", "text": "<@U_BOT> 검토", "blocks": _rich(_USER_SELF),
        }
        assert _listener().from_message(event) is None

    def test_bot_remark_without_mention_in_blocks_too_filtered(self) -> None:
        event = {
            "type": "message", "channel": "C1", "bot_id": "B_PEER", "ts": "2.0",
            "thread_ts": "1.0", "text": "혼잣말",
            "blocks": _rich({"type": "text", "text": "혼잣말"}),
        }
        assert _listener().from_message(event) is None

    def test_my_message_is_filtered_even_if_blocks_contain_my_mention(self) -> None:
        event = {
            "type": "message", "channel": "C1", "bot_id": "B_BOT", "ts": "2.0",
            "thread_ts": "1.0", "text": "요약", "blocks": _rich(_USER_SELF),
        }
        assert _listener().from_message(event) is None

    def test_edit_events_are_filtered_out(self) -> None:
        event = {
            "type": "message", "subtype": "message_changed", "channel": "C1",
            "bot_id": "B_PEER", "ts": "2.0", "text": "", "blocks": _rich(_USER_SELF),
        }
        assert _listener().from_message(event) is None

    def test_bot_to_bot_round_trip_limit_applies(self) -> None:
        limiter = PeerExchangeLimiter(limit=1)
        listener = _listener(peer_limiter=limiter)
        event = {
            "type": "message", "channel": "C1", "bot_id": "B_PEER", "ts": "2.0",
            "thread_ts": "1.0", "text": "검토", "blocks": _rich(_USER_SELF),
        }
        assert listener.from_message(event) is not None
        assert listener.from_message({**event, "ts": "3.0"}) is None


class TestAppMentionBotVerdict:
    def test_judges_app_mention_sent_by_bot_by_blocks_mention_too(self) -> None:
        event = {
            "channel": "C1", "bot_id": "B_PEER", "ts": "1.0",
            "text": "미리보기", "blocks": _rich(_USER_SELF),
        }
        assert _listener().from_app_mention(event) is not None
