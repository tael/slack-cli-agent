"""SlackOriginAliveChecker: True alive / False deleted / None unknown."""

from __future__ import annotations

from typing import Any

from slack_sdk.errors import SlackClientError

from slack_cli_agent.slack.origin_alive import SlackOriginAliveChecker


class FakeSlackError(SlackClientError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"error": code}


class FakeClient:
    def __init__(self, *, reply=None, raise_exc: Exception | None = None) -> None:
        self._reply = reply
        self._raise = raise_exc
        self.calls: list[dict[str, Any]] = []

    def conversations_replies(self, **kwargs: Any):
        self.calls.append(kwargs)
        if self._raise is not None:
            raise self._raise
        return self._reply


def test_when_the_list_has_ts_alive_is_true() -> None:
    client = FakeClient(reply={"messages": [{"ts": "111.222"}]})
    assert SlackOriginAliveChecker(client).alive("C1", "111.222") is True


def test_thread_not_found_is_deleted_false() -> None:
    client = FakeClient(raise_exc=FakeSlackError("thread_not_found"))
    assert SlackOriginAliveChecker(client).alive("C1", "111.222") is False


def test_message_not_found_is_also_deleted_false() -> None:
    client = FakeClient(raise_exc=FakeSlackError("message_not_found"))
    assert SlackOriginAliveChecker(client).alive("C1", "111.222") is False


def test_other_error_is_unknown_none() -> None:
    """A failed lookup is not decided as deleted; None is escalated by the sending side."""
    client = FakeClient(raise_exc=FakeSlackError("ratelimited"))
    assert SlackOriginAliveChecker(client).alive("C1", "111.222") is None


def test_succeeded_but_absent_from_list_is_unknown_none() -> None:
    """A call that succeeded but did not find the ts is not decided as deleted."""
    client = FakeClient(reply={"messages": [{"ts": "999.000"}]})
    assert SlackOriginAliveChecker(client).alive("C1", "111.222") is None


def test_unknown_none_even_if_response_is_empty() -> None:
    client = FakeClient(reply={})
    assert SlackOriginAliveChecker(client).alive("C1", "111.222") is None


def test_confirmation_uses_conversations_replies_with_limit() -> None:
    client = FakeClient(reply={"messages": [{"ts": "111.222"}]})
    SlackOriginAliveChecker(client).alive("C1", "111.222")
    assert client.calls[0]["channel"] == "C1"
    assert client.calls[0]["ts"] == "111.222"
    assert client.calls[0]["limit"] >= 1
