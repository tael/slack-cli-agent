"""Splitting keeps every character, repeats table headers, and keeps the trailing note."""

from __future__ import annotations

from typing import Any

from slack_sdk.errors import SlackApiError

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.render.blocks import BlockBuilder
from slack_cli_agent.render.markdown import MarkdownConverter
from slack_cli_agent.render.splitter import ContentSplitter
from slack_cli_agent.render.verifier import SplitVerifier
from slack_cli_agent.slack.publisher import MessagePublisher

SETTINGS = RuntimeSettings()
LIMIT = SETTINGS.markdown_block_limit
BLOCKS = BlockBuilder("봇")
SPLITTER = ContentSplitter(SETTINGS, BLOCKS)
VERIFIER = SplitVerifier(SETTINGS)


def test_oversized_line_among_short_lines_is_cut() -> None:
    text = "짧은줄\n" + "가" * 20000 + "\n끝"
    for chunks in (SPLITTER.split_for_blocks(text), VERIFIER.safe_fallback(text)):
        assert all(len(c) <= LIMIT for c in chunks)
        assert "".join(chunks).replace("\n", "") == text.replace("\n", "")


def test_oversized_line_in_fence_and_quote_is_cut() -> None:
    for text in ("```\n" + "a" * 20000 + "\n```", "> " + "b" * 20000 + "\n> 둘"):
        chunks = SPLITTER.split_for_blocks(text)
        assert all(len(c) <= LIMIT for c in chunks)
        assert sum(c.count("a") + c.count("b") for c in chunks) == 20000


def test_every_table_piece_after_a_paragraph_has_the_header() -> None:
    rows = "\n".join(f"| 행{i} | {'x' * 60} |" for i in range(200))
    chunks = SPLITTER.split_for_blocks("문단입니다\n\n| 이름 | 값 |\n|---|---|\n" + rows)
    assert len(chunks) > 1
    for chunk in chunks:
        assert "| 이름 | 값 |" in chunk
    assert sum(c.count("| 행") for c in chunks) == 200


def test_short_answer_is_unchanged() -> None:
    text = "문단\n\n| a | b |\n|---|---|\n| 1 | 2 |"
    assert SPLITTER.split_for_blocks(text) == [text]


class _Client:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if "blocks" in kwargs and len(self.calls) == 1:
            reason = "must be less than 50 items allowed [json-pointer:/blocks]"
            err = {"ok": False, "error": "invalid_blocks", "errors": [reason]}
            raise SlackApiError("invalid_blocks", err)
        return {"ok": True, "ts": f"{len(self.calls)}.0"}


def test_note_survives_block_limit_resplit() -> None:
    client = _Client()
    pub = MessagePublisher(
        client=client, settings=SETTINGS, markdown=MarkdownConverter(), splitter=SPLITTER,
        verifier=VERIFIER, blocks=BLOCKS, bot_display_name="봇",
    )
    body = "\n\n".join(f"## 제목{i}\n내용{i}" for i in range(8))
    pub.post_receipt("C1", "1.0", f"{body}\n\n> 참고 문구", rich=True)
    last = client.calls[-1]
    contexts = [b for b in last["blocks"] if b["type"] == "context"]
    assert contexts and contexts[-1]["elements"][0]["text"] == "참고 문구"
