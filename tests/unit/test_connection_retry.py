"""Connection resets are resent a bounded number of times, writes only when unsent."""

from __future__ import annotations

import logging
import socket
from typing import Any
from urllib.error import URLError

import pytest

from slack_cli_agent.slack.connection_retry import CONNECTION_RETRIES, SlackConnectionRetryHandler
from slack_cli_agent.slack.web_client import web_client

OK_BODY = '{"ok": true, "messages": []}'


class Transport:
    """Stands in for the HTTP layer: raises each queued error, then answers."""

    def __init__(self, errors: list[Exception]) -> None:
        self.errors = errors
        self.calls = 0

    def __call__(self, url: str, req: Any) -> dict[str, Any]:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return {"status": 200, "headers": {}, "body": OK_BODY}


def build(monkeypatch: pytest.MonkeyPatch, errors: list[Exception]) -> tuple[Any, Transport, list[float]]:
    client = web_client("xoxb-test")
    sleeps: list[float] = []
    for handler in client.retry_handlers:
        if isinstance(handler, SlackConnectionRetryHandler):
            handler._sleep = sleeps.append
    transport = Transport(errors)
    monkeypatch.setattr(client, "_perform_urllib_http_request_internal", transport)
    return client, transport, sleeps


def test_single_reset_is_resent_once_and_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    client, transport, sleeps = build(monkeypatch, [ConnectionResetError(54, "reset")])

    reply = client.conversations_replies(channel="C1", ts="1.0")

    assert reply["ok"] is True
    assert transport.calls == 2
    assert len(sleeps) == 1


def test_repeated_reset_stops_at_the_bound_and_logs_method(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    errors: list[Exception] = [ConnectionResetError(54, "reset") for _ in range(10)]
    client, transport, sleeps = build(monkeypatch, errors)

    with caplog.at_level(logging.WARNING), pytest.raises(ConnectionResetError):
        client.conversations_replies(channel="C1", ts="1.0")

    assert transport.calls == CONNECTION_RETRIES + 1
    assert len(sleeps) == CONNECTION_RETRIES
    assert any("연결 오류" in r.getMessage() and "conversations.replies" in r.getMessage() for r in caplog.records)


def test_post_message_is_not_resent_after_a_reset(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client, transport, sleeps = build(monkeypatch, [ConnectionResetError(54, "reset")])

    with caplog.at_level(logging.WARNING), pytest.raises(ConnectionResetError):
        client.chat_postMessage(channel="C1", text="hi")

    assert transport.calls == 1
    assert sleeps == []
    assert any("chat.postMessage" in r.getMessage() for r in caplog.records)


def test_post_message_is_resent_when_the_connection_never_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, transport, _ = build(monkeypatch, [URLError(socket.gaierror(8, "no dns"))])

    assert client.chat_postMessage(channel="C1", text="hi")["ok"] is True
    assert transport.calls == 2


def test_chat_update_is_resent_after_a_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    client, transport, _ = build(monkeypatch, [ConnectionResetError(54, "reset")])

    assert client.chat_update(channel="C1", ts="1.0", text="hi")["ok"] is True
    assert transport.calls == 2


def test_other_errors_are_not_resent(monkeypatch: pytest.MonkeyPatch) -> None:
    client, transport, _ = build(monkeypatch, [ValueError("boom")])

    with pytest.raises(ValueError):
        client.conversations_replies(channel="C1", ts="1.0")

    assert transport.calls == 1
