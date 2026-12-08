"""Rich message edits back up the original and verify by re-reading afterward.

- backup_original: before chat.update, save the current body (markdown block text, else message text)
  to a file in the state dir; if the read fails, stop without editing.
- verify: re-read after the edit and check the stored block types; if headings, tables or dividers
  were written but only rich_text remains, the conversion did not apply.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import SlackError
from slack_cli_agent.observability.audit import IncidentKind
from slack_cli_agent.render.blocks import BlockBuilder
from slack_cli_agent.render.markdown import MarkdownConverter
from slack_cli_agent.render.splitter import ContentSplitter
from slack_cli_agent.render.verifier import SplitVerifier
from slack_cli_agent.slack.publisher import MessagePublisher


class FakeClient:

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._replies: list[dict] = []
        self._history: list[dict] = []

    def queue_replies(self, response: dict) -> None:
        self._replies.append(response)

    def queue_history(self, response: dict) -> None:
        self._history.append(response)

    def conversations_replies(self, **kwargs: Any) -> dict:
        self.calls.append(("conversations_replies", kwargs))
        return self._replies.pop(0) if self._replies else {"messages": []}

    def conversations_history(self, **kwargs: Any) -> dict:
        self.calls.append(("conversations_history", kwargs))
        return self._history.pop(0) if self._history else {"messages": []}

    def chat_update(self, **kwargs: Any) -> dict:
        self.calls.append(("chat_update", kwargs))
        return {"ok": True}

    def kinds(self) -> list[str]:
        return [name for name, _ in self.calls]


def make_publisher(
    client: FakeClient, backup_dir: Path | None, audit: list | None = None
) -> MessagePublisher:
    settings = RuntimeSettings()
    blocks = BlockBuilder("테스트봇")
    sink = None
    if audit is not None:
        def sink(**fields: Any) -> None:
            audit.append(fields)
    clock = iter([1700000000.0, 1700000001.0, 1700000002.0]).__next__
    return MessagePublisher(
        client=client,
        settings=settings,
        markdown=MarkdownConverter(),
        splitter=ContentSplitter(settings, blocks),
        verifier=SplitVerifier(settings),
        blocks=blocks,
        bot_display_name="테스트봇",
        audit=sink,
        backup_dir=backup_dir,
        clock=clock,
    )


def _msg(ts: str, *, markdown: str | None = None, text: str = "", blocks: list | None = None) -> dict:
    out: dict[str, Any] = {"ts": ts, "text": text}
    if markdown is not None:
        out["blocks"] = [{"type": "markdown", "text": markdown}]
    if blocks is not None:
        out["blocks"] = blocks
    return out


class TestRewriteBackup:
    def test_수정전_원문을_상태디렉터리에_백업한다(self, tmp_path: Path) -> None:
        client = FakeClient()
        client.queue_replies({"messages": [_msg("100.0", markdown="원래 본문")]})  # backup
        client.queue_replies({"messages": [_msg("100.0", blocks=[{"type": "rich_text"}])]})  # verify
        pub = make_publisher(client, tmp_path)

        pub.update("C1", "100.0", "고친 본문", rich=True)

        saved = list(tmp_path.glob("C1_100.0_*.md"))
        assert len(saved) == 1
        assert saved[0].read_text() == "원래 본문"
        assert "chat_update" in client.kinds()
        assert client.kinds().index("conversations_replies") < client.kinds().index("chat_update")

    def test_markdown블록이_없으면_message_text를_백업한다(self, tmp_path: Path) -> None:
        client = FakeClient()
        client.queue_replies({"messages": [_msg("100.0", text="평문 원문")]})
        client.queue_replies({"messages": [_msg("100.0", blocks=[{"type": "rich_text"}])]})
        pub = make_publisher(client, tmp_path)

        pub.update("C1", "100.0", "고침", rich=True)

        saved = list(tmp_path.glob("C1_100.0_*.md"))
        assert saved[0].read_text() == "평문 원문"

    def test_replies가_비면_history로_원문을_찾는다(self, tmp_path: Path) -> None:
        client = FakeClient()
        client.queue_replies({"messages": []})  # replies miss
        client.queue_history({"messages": [_msg("100.0", markdown="기록 본문")]})  # history hit
        client.queue_replies({"messages": [_msg("100.0", blocks=[{"type": "rich_text"}])]})
        pub = make_publisher(client, tmp_path)

        pub.update("C1", "100.0", "고침", rich=True)

        saved = list(tmp_path.glob("C1_100.0_*.md"))
        assert saved[0].read_text() == "기록 본문"

    def test_원문조회_실패시_고치지_않고_멈춘다(self, tmp_path: Path) -> None:
        client = FakeClient()
        client.queue_replies({"messages": []})
        client.queue_history({"messages": []})
        pub = make_publisher(client, tmp_path)

        with pytest.raises(SlackError):
            pub.update("C1", "100.0", "고침", rich=True)

        assert "chat_update" not in client.kinds()
        assert list(tmp_path.glob("*.md")) == []

    def test_수정후_rich_text만_남으면_경고를_기록한다(self, tmp_path: Path) -> None:
        audit: list[dict] = []
        client = FakeClient()
        client.queue_replies({"messages": [_msg("100.0", markdown="원문")]})
        # Heading written but only one rich_text block saved: conversion failed.
        client.queue_replies({"messages": [_msg("100.0", blocks=[{"type": "rich_text"}])]})
        pub = make_publisher(client, tmp_path, audit=audit)

        pub.update("C1", "100.0", "## 제목\n\n본문", rich=True)

        kinds = [a.get("kind") for a in audit]
        assert IncidentKind.REWRITE_UNCONVERTED.value in kinds

    def test_변환이_정상이면_경고하지_않는다(self, tmp_path: Path) -> None:
        audit: list[dict] = []
        client = FakeClient()
        client.queue_replies({"messages": [_msg("100.0", markdown="원문")]})
        client.queue_replies(
            {"messages": [_msg("100.0", blocks=[{"type": "header"}, {"type": "rich_text"}])]}
        )
        pub = make_publisher(client, tmp_path, audit=audit)

        pub.update("C1", "100.0", "## 제목\n\n본문", rich=True)

        kinds = [a.get("kind") for a in audit]
        assert IncidentKind.REWRITE_UNCONVERTED.value not in kinds

    def test_블록표기_없는_본문은_rich_text만_남아도_정상이다(self, tmp_path: Path) -> None:
        audit: list[dict] = []
        client = FakeClient()
        client.queue_replies({"messages": [_msg("100.0", markdown="원문")]})
        client.queue_replies({"messages": [_msg("100.0", blocks=[{"type": "rich_text"}])]})
        pub = make_publisher(client, tmp_path, audit=audit)

        # Without headings, tables or dividers a single rich_text block is normal.
        pub.update("C1", "100.0", "그냥 **굵은** 한 문단", rich=True)

        kinds = [a.get("kind") for a in audit]
        assert IncidentKind.REWRITE_UNCONVERTED.value not in kinds

    def test_backup_dir_미설정이면_백업도_검증도_생략한다(self, tmp_path: Path) -> None:
        client = FakeClient()
        pub = make_publisher(client, backup_dir=None)

        result = pub.update("C1", "100.0", "## 제목\n\n본문", rich=True)

        assert client.kinds() == ["chat_update"]
        assert "markdown" in result
        assert list(tmp_path.glob("*.md")) == []
