"""Every Slack WebClient comes from one factory that retries on HTTP 429."""

from __future__ import annotations

import re
from pathlib import Path

from slack_sdk.http_retry.builtin_handlers import (
    ConnectionErrorRetryHandler,
    RateLimitErrorRetryHandler,
)

from slack_cli_agent.slack.web_client import web_client

SRC = Path(__file__).resolve().parents[2] / "src" / "slack_cli_agent"


def test_429_is_resent_up_to_twice() -> None:
    client = web_client("xoxb-test")

    rate = [h for h in client.retry_handlers if isinstance(h, RateLimitErrorRetryHandler)]
    assert len(rate) == 1
    assert rate[0].max_retry_count == 2


def test_one_bounded_connection_retry_handler() -> None:
    client = web_client("xoxb-test")

    conn = [h for h in client.retry_handlers if isinstance(h, ConnectionErrorRetryHandler)]
    assert len(conn) == 1
    assert conn[0].max_retry_count == 2


def test_passes_token_and_header() -> None:
    client = web_client("xoxp-test", headers={"Cookie": "d=abc"})

    assert client.token == "xoxp-test"
    assert client.headers.get("Cookie") == "d=abc"


def test_never_builds_webclient_directly_outside_the_factory() -> None:
    direct = re.compile(r"\bWebClient\(")
    offenders = [
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if path.name != "web_client.py" and direct.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
