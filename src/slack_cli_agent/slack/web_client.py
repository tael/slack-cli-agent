"""The one place a Slack WebClient is built, so every caller gets the same retries."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# slack_sdk does not retry HTTP 429 unless a handler is attached; it then
# waits for the Retry-After the response names.
RATE_LIMIT_RETRIES = 2


def web_client(token: str, *, headers: Mapping[str, str] | None = None) -> Any:
    # Lazy so modules that only build fakes don't need the SDK.
    from slack_sdk import WebClient
    from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler
    from slack_sdk.http_retry.handler import RetryHandler

    client = WebClient(token=token, headers=dict(headers or {}))
    handlers: list[RetryHandler] = list(client.retry_handlers)
    handlers.append(RateLimitErrorRetryHandler(max_retry_count=RATE_LIMIT_RETRIES))
    client.retry_handlers = handlers
    return client
