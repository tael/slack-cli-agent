"""Bounded retry for Slack Web API calls that failed on the connection.

slack_sdk's stock handler retries once on a reset, whatever the method. A reset
can arrive after Slack already took the request, so resending a call that
creates something (a message, an upload) can post it twice. Those methods are
resent here only when the failure proves nothing was sent;
chat.postMessage is checked and resent by verified_post.
"""

from __future__ import annotations

import logging
import socket
import time
from collections.abc import Callable
from urllib.error import URLError

from slack_sdk.http_retry.builtin_handlers import ConnectionErrorRetryHandler
from slack_sdk.http_retry.builtin_interval_calculators import BackoffRetryIntervalCalculator
from slack_sdk.http_retry.request import HttpRequest
from slack_sdk.http_retry.response import HttpResponse
from slack_sdk.http_retry.state import RetryState

log = logging.getLogger(__name__)

CONNECTION_RETRIES = 2

# Methods that create something on every accepted request.
NON_IDEMPOTENT_METHODS = frozenset(
    {
        "chat.postMessage",
        "chat.postEphemeral",
        "chat.meMessage",
        "chat.scheduleMessage",
        "files.upload",
        "files.completeUploadExternal",
    }
)

# Failures raised before any byte reached Slack.
_NOT_SENT_REASONS = (socket.gaierror, ConnectionRefusedError)


def api_method_of(request: HttpRequest) -> str:
    return request.url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]


def provably_unsent(error: Exception) -> bool:
    return isinstance(error, URLError) and isinstance(error.reason, _NOT_SENT_REASONS)


class SlackConnectionRetryHandler(ConnectionErrorRetryHandler):
    """Connection-error retry that skips resends which could duplicate a write."""

    def __init__(
        self,
        max_retry_count: int = CONNECTION_RETRIES,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(
            max_retry_count=max_retry_count,
            interval_calculator=BackoffRetryIntervalCalculator(),
        )
        self._sleep = sleep

    def can_retry(
        self,
        *,
        state: RetryState,
        request: HttpRequest,
        response: HttpResponse | None = None,
        error: Exception | None = None,
    ) -> bool:
        if error is None:
            return False
        method = api_method_of(request)
        if method in NON_IDEMPOTENT_METHODS and not provably_unsent(error):
            retry = False
        else:
            retry = super().can_retry(state=state, request=request, response=response, error=error)
        if not retry and self._matches(error):
            log.warning(
                "슬랙 API 연결 오류로 호출이 실패했다 : method=%s 시도=%d 오류=%s",
                method,
                state.current_attempt + 1,
                error,
            )
        return retry

    def prepare_for_next_attempt(
        self,
        *,
        state: RetryState,
        request: HttpRequest,
        response: HttpResponse | None = None,
        error: Exception | None = None,
    ) -> None:
        state.next_attempt_requested = True
        self._sleep(self.interval_calculator.calculate_sleep_duration(state.current_attempt))
        state.increment_current_attempt()

    def _matches(self, error: Exception) -> bool:
        return isinstance(error, tuple(self.error_types_to_do_retries))
