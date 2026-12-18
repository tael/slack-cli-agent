"""The shared helpers that replaced copies: block text, JSON state files and the
process-group run."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.guard import plan_start
from slack_cli_agent.guard.process_group import run_in_group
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


class TestRunInGroup:
    def test_captures_output_and_feeds_stdin(self) -> None:
        done = run_in_group(["cat"], input_text="hello", timeout=10)
        assert (done.returncode, done.stdout) == (0, "hello")

    def test_timeout_kills_a_lingering_grandchild_and_raises(self) -> None:
        with pytest.raises(subprocess.TimeoutExpired):
            run_in_group(["sh", "-c", "sleep 30 & sleep 30"], input_text="", timeout=0.5)

    def test_plan_start_call_uses_the_same_group_kill(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        fake = tmp_path / "claude"
        fake.write_text("#!/bin/sh\nsleep 30 &\nsleep 30\n", encoding="utf-8")
        fake.chmod(0o755)
        monkeypatch.setattr(shutil, "which", lambda _name: str(fake))
        seen: dict[str, Any] = {}
        with pytest.raises(subprocess.TimeoutExpired) as raised:
            plan_start._call_claude("p", "haiku", 0.5, seen)
        assert raised.value.timeout == 0.5
