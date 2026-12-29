"""A failed csv upload is reposted inline in full, or reported as partial."""

from __future__ import annotations

from typing import Any

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import PartialPostError
from slack_cli_agent.render.blocks import BlockBuilder
from slack_cli_agent.render.markdown import MarkdownConverter
from slack_cli_agent.render.splitter import ContentSplitter
from slack_cli_agent.render.verifier import SplitVerifier
from slack_cli_agent.slack.publisher import MessagePublisher

CSV = "\n".join(["이름,수량"] + [f"행{i:04d},{i}" for i in range(700)]) + "\n"


class Client:
    def __init__(self, post_failures_after: int | None = None) -> None:
        self.posts: list[dict[str, Any]] = []
        self._fail_after = post_failures_after

    def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
        if self._fail_after is not None and len(self.posts) >= self._fail_after:
            raise OSError("post down")
        self.posts.append(kwargs)
        return {"ok": True, "ts": f"{len(self.posts)}.0"}

    def files_upload_v2(self, **kwargs: Any) -> dict[str, Any]:
        raise OSError("upload down")


def _publisher(client: Client) -> MessagePublisher:
    settings = RuntimeSettings()
    blocks = BlockBuilder("봇")
    return MessagePublisher(
        client=client, settings=settings, markdown=MarkdownConverter(),
        splitter=ContentSplitter(settings, blocks), verifier=SplitVerifier(settings),
        blocks=blocks, bot_display_name="테스트봇",
    )


def test_long_csv_is_reposted_in_order_across_messages() -> None:
    client = Client()
    _publisher(client).post("C1", "100.0", f"집계:\n```csv\n{CSV}```", rich=False)
    texts = [p["text"] for p in client.posts[1:]]
    assert len(texts) > 1
    assert all(len(t) <= 3900 for t in texts)
    bodies = [t.split("```\n", 1)[1].removesuffix("```") for t in texts]
    assert "".join(bodies) == CSV


def test_repost_failure_midway_is_not_reported_as_success() -> None:
    client = Client(post_failures_after=2)
    with pytest.raises(PartialPostError) as info:
        _publisher(client).post("C1", "100.0", f"집계:\n```csv\n{CSV}```", rich=False)
    assert info.value.sent == 1
