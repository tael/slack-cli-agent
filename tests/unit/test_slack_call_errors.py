"""SLACK_CALL_ERRORS covers what a Slack client call raises and nothing wider."""

from __future__ import annotations

from http.client import IncompleteRead
from typing import Any
from urllib.error import URLError

import pytest
from slack_sdk.errors import SlackApiError, SlackRequestError

from slack_cli_agent.slack.call_errors import SLACK_CALL_ERRORS
from slack_cli_agent.slack.reactions import ReactionMarker


class _RaisingClient:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def reactions_add(self, **kwargs: Any) -> None:
        raise self._exc


@pytest.mark.parametrize(
    "exc",
    [
        SlackApiError("ratelimited", {"ok": False, "error": "ratelimited"}),
        SlackRequestError("bad request"),
        URLError("unreachable"),
        TimeoutError("timed out"),
        ConnectionResetError("reset"),
        IncompleteRead(b"partial"),
    ],
)
def test_slack_call_failures_are_caught(exc: Exception) -> None:
    assert isinstance(exc, SLACK_CALL_ERRORS)
    ReactionMarker(_RaisingClient(exc)).add("C1", "1.0", "eyes")


@pytest.mark.parametrize("exc", [ValueError("bug"), KeyError("bug"), AttributeError("bug")])
def test_a_programming_error_is_not_swallowed(exc: Exception) -> None:
    assert not isinstance(exc, SLACK_CALL_ERRORS)
    with pytest.raises(type(exc)):
        ReactionMarker(_RaisingClient(exc)).add("C1", "1.0", "eyes")
