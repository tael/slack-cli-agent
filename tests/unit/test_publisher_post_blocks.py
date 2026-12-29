"""post_blocks sends a caller-built Block Kit payload, with a plain-text retry."""

from __future__ import annotations

from typing import Any

import pytest
from slack_sdk.errors import SlackApiError

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import SlackError
from slack_cli_agent.render.blocks import BlockBuilder
from slack_cli_agent.render.markdown import MarkdownConverter
from slack_cli_agent.render.splitter import ContentSplitter
from slack_cli_agent.render.verifier import SplitVerifier
from slack_cli_agent.slack.publisher import MessagePublisher

BLOCKS = [{"type": "header", "text": {"type": "plain_text", "text": "제목"}}]


class Client:
    def __init__(self, errors: list[str] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._errors = errors or []

    def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self._errors:
            code = self._errors.pop(0)
            if not code:
                return {"ok": True, "ts": "5.0"}
            raise SlackApiError(code, {"ok": False, "error": code})
        return {"ok": True, "ts": "5.0"}


def _publisher(client: Client) -> MessagePublisher:
    settings = RuntimeSettings()
    blocks = BlockBuilder("봇")
    return MessagePublisher(
        client=client, settings=settings, markdown=MarkdownConverter(),
        splitter=ContentSplitter(settings, blocks), verifier=SplitVerifier(settings),
        blocks=blocks, bot_display_name="봇",
    )


def test_posts_blocks_with_text_fallback_in_thread() -> None:
    client = Client()
    assert _publisher(client).post_blocks("C1", "1.0", "폴백", BLOCKS) == "1.0"
    assert client.calls == [{"channel": "C1", "text": "폴백", "blocks": BLOCKS, "thread_ts": "1.0"}]


def test_top_level_post_returns_its_own_ts() -> None:
    client = Client()
    assert _publisher(client).post_blocks("C1", "", "폴백", BLOCKS) == "5.0"
    assert "thread_ts" not in client.calls[0]


def test_dm_is_never_threaded() -> None:
    client = Client()
    _publisher(client).post_blocks("D1", "1.0", "폴백", BLOCKS)
    assert "thread_ts" not in client.calls[0]


def test_rejected_blocks_retry_as_plain_text() -> None:
    client = Client(["invalid_blocks"])
    assert _publisher(client).post_blocks("C1", "", "폴백", BLOCKS) == "5.0"
    assert "blocks" not in client.calls[1] and client.calls[1]["text"] == "폴백"


def test_other_failure_raises_slack_error() -> None:
    with pytest.raises(SlackError):
        _publisher(Client(["ratelimited"])).post_blocks("C1", "", "폴백", BLOCKS)


def test_receipt_plain_fallback_cut_midway_is_partial() -> None:
    from slack_cli_agent.core.errors import PartialPostError

    client = Client(["invalid_blocks", "", "internal_error"])
    body = "\n\n".join(f"문단 {i} " + "가" * 900 for i in range(12))
    with pytest.raises(PartialPostError) as info:
        _publisher(client).post_receipt("C1", "1.0", body, rich=True)
    assert info.value.sent == 1
    assert len(client.calls) == 4
