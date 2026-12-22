"""The one place a Slack WebClient is built, so every caller gets the same retries."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .connection_retry import SlackConnectionRetryHandler
from .verified_post import VerifyingWebClient

# slack_sdk does not retry HTTP 429 unless a handler is attached; it then
# waits for the Retry-After the response names.
RATE_LIMIT_RETRIES = 2


def web_client(token: str, *, headers: Mapping[str, str] | None = None) -> Any:
    # Lazy so modules that only build fakes don't need the SDK.
    from slack_sdk.http_retry.builtin_handlers import ConnectionErrorRetryHandler, RateLimitErrorRetryHandler
    from slack_sdk.http_retry.handler import RetryHandler

    client = VerifyingWebClient(token=token, headers=dict(headers or {}))
    handlers: list[RetryHandler] = [h for h in client.retry_handlers if not isinstance(h, ConnectionErrorRetryHandler)]
    handlers.append(SlackConnectionRetryHandler())
    handlers.append(RateLimitErrorRetryHandler(max_retry_count=RATE_LIMIT_RETRIES))
    client.retry_handlers = handlers
    return client
