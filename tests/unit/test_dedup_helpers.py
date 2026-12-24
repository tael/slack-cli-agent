"""The shared helpers that replaced copies: block text and JSON state files."""

from __future__ import annotations

from pathlib import Path

import pytest

from slack_cli_agent.sim.workspace import visible_text
from slack_cli_agent.slack.blocks import blocks_text, event_body
from slack_cli_agent.storage.json_file import read_json_mapping


class TestBlocksText:
    def test_markdown_section_and_context_blocks_read_one_line_per_block(self) -> None:
        blocks = [
            {"type": "markdown", "text": "first\n\nsecond"},
            {"type": "section", "text": {"type": "mrkdwn", "text": "sec"}},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": "tail"}]},
        ]
        assert blocks_text(blocks) == "first\n\nsecond\nsec\ntail"

    def test_empty_blocks_and_none_give_nothing(self) -> None:
        assert blocks_text(None) == ""
        assert blocks_text([{"type": "divider"}, "x", None]) == ""

    def test_event_body_is_the_stripped_blocks_text_else_text(self) -> None:
        assert event_body({"blocks": [{"type": "markdown", "text": " a \n"}], "text": "t"}) == "a"
        assert event_body({"blocks": [], "text": "t"}) == "t"

    def test_sim_screen_text_reads_nested_rich_text_like_slack_events_do(self) -> None:
        rich = {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [
            {"type": "text", "text": "hi "}, {"type": "user", "user_id": "U1"}]}]}
        message = {"blocks": [rich], "text": "fallback"}
        assert visible_text(message) == "hi <@U1>\n"
        assert visible_text({"text": "only"}) == "only"


class TestReadJsonMapping:
    def test_object_is_returned(self, tmp_path: Path) -> None:
        path = tmp_path / "s.json"
        path.write_text('{"a": 1}', encoding="utf-8")
        assert read_json_mapping(path) == {"a": 1}

    @pytest.mark.parametrize("content", ["", "{bad", "[1, 2]", '"x"', "null"])
    def test_damaged_or_non_object_content_gives_empty(self, tmp_path: Path, content: str) -> None:
        path = tmp_path / "s.json"
        path.write_text(content, encoding="utf-8")
        assert read_json_mapping(path) == {}

    def test_missing_file_and_bad_encoding_give_empty(self, tmp_path: Path) -> None:
        assert read_json_mapping(tmp_path / "none.json") == {}
        path = tmp_path / "b.json"
        path.write_bytes(b"\xff\xfe\x00")
        assert read_json_mapping(path) == {}
