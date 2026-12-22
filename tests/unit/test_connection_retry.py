"""Connection resets are resent a bounded number of times; a reset post is checked first."""

from __future__ import annotations

import json
import logging
import socket
from typing import Any
from urllib.error import URLError

import pytest

from slack_cli_agent.slack.connection_retry import CONNECTION_RETRIES, SlackConnectionRetryHandler
from slack_cli_agent.slack.web_client import web_client

BOT = "UBOT"


class Transport:
    """Stands in for the HTTP layer: raises each queued error, then answers."""

    def __init__(self, errors: list[Exception]) -> None:
        self.errors = errors
        self.calls = 0
        self.urls: list[str] = []
        self.history: list[dict[str, Any]] | None = None
        self.lookup_fails = False

    def __call__(self, url: str, req: Any) -> dict[str, Any]:
        self.urls.append(url)
        method = url.rsplit("/", 1)[-1]
        if method == "auth.test":
            return self._ok({"ok": True, "user_id": BOT})
        if self.history is not None and method in ("conversations.history", "conversations.replies"):
            if self.lookup_fails:
                raise OSError("lookup down")
            return self._ok({"ok": True, "messages": self.history})
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return self._ok({"ok": True, "ts": "9.9"})

    @staticmethod
    def _ok(body: dict[str, Any]) -> dict[str, Any]:
        return {"status": 200, "headers": {}, "body": json.dumps(body)}

    def sends(self, method: str) -> int:
        return sum(1 for u in self.urls if u.endswith("/" + method))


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


def test_reset_post_found_in_channel_is_not_resent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, transport, _ = build(monkeypatch, [ConnectionResetError(54, "reset")])
    transport.history = [{"text": "hi", "user": BOT, "ts": "5.5"}]

    reply = client.chat_postMessage(channel="C1", text="hi")

    assert reply["ts"] == "5.5"
    assert transport.sends("chat.postMessage") == 1
    assert transport.sends("conversations.history") == 1


def test_reset_thread_post_is_looked_up_in_the_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    client, transport, _ = build(monkeypatch, [ConnectionResetError(54, "reset")])
    transport.history = [{"text": "hi", "user": BOT, "ts": "5.5"}]

    reply = client.chat_postMessage(channel="C1", text="hi", thread_ts="1.0")

    assert reply["ts"] == "5.5"
    assert transport.sends("conversations.replies") == 1
    assert transport.sends("conversations.history") == 0
    assert transport.sends("chat.postMessage") == 1


def test_reset_post_not_found_is_resent_once(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    client, transport, _ = build(monkeypatch, [ConnectionResetError(54, "reset")])
    transport.history = [
        {"text": "hi", "user": "UOTHER", "ts": "5.1"},
        {"text": "other text", "user": BOT, "ts": "5.2"},
    ]

    with caplog.at_level(logging.WARNING):
        reply = client.chat_postMessage(channel="C1", text="hi")

    assert reply["ts"] == "9.9"
    assert transport.sends("conversations.history") == 1
    assert transport.sends("chat.postMessage") == 2


def test_reset_post_with_failing_lookup_is_resent_once_and_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client, transport, _ = build(monkeypatch, [ConnectionResetError(54, "reset")])
    transport.history = []
    transport.lookup_fails = True

    with caplog.at_level(logging.WARNING):
        reply = client.chat_postMessage(channel="C1", text="hi")

    assert reply["ts"] == "9.9"
    assert transport.sends("chat.postMessage") == 2
    assert any("확인 조회가 실패" in r.getMessage() for r in caplog.records)


def test_second_reset_after_the_verified_resend_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, transport, _ = build(monkeypatch, [ConnectionResetError(54, "reset"), ConnectionResetError(54, "reset")])

    transport.history = []

    with pytest.raises(ConnectionResetError):
        client.chat_postMessage(channel="C1", text="hi")

    assert transport.sends("chat.postMessage") == 2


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
