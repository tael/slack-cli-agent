"""A post Slack stored but never answered is not posted twice, over a real socket."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from slack_sdk.errors import SlackApiError

from slack_cli_agent.core.pipeline_publish import _post_once_more
from slack_cli_agent.slack.web_client import web_client

CLIENT_TIMEOUT_SEC = 0.2


class FakeSlack(ThreadingHTTPServer):
    """Each chat.postMessage takes the next planned outcome, then "ok"."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.plan: list[str] = []
        self.stored: list[dict[str, Any]] = []
        self.sends = 0
        self.lookups = 0
        self.release = threading.Event()


class _Handler(BaseHTTPRequestHandler):
    server: FakeSlack

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path.endswith("/conversations.history"):
            self.server.lookups += 1
            self._reply({"ok": True, "messages": self.server.stored})
            return
        self.server.sends += 1
        outcome = self.server.plan.pop(0) if self.server.plan else "ok"
        if outcome == "reject":
            self._reply({"ok": False, "error": "channel_not_found"})
            return
        ts = f"{time.time():.6f}"
        if not outcome.startswith("lose_"):
            self.server.stored.append({"ts": ts, "metadata": json.loads(body)["metadata"]})
        if outcome.endswith("timeout"):
            self.server.release.wait(5)
            self.close_connection = True
        elif outcome.endswith("truncate"):
            self._reply({"ok": True, "ts": ts}, missing=10)
        elif outcome.endswith("disconnect"):
            self.close_connection = True
        else:
            self._reply({"ok": True, "ts": ts})

    def _reply(self, answer: dict[str, Any], *, missing: int = 0) -> None:
        data = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data) + missing))
        self.end_headers()
        self.wfile.write(data)
        if missing:
            self.close_connection = True

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        pass


@pytest.fixture
def slack(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSlack]:
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    server = FakeSlack()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield server
    server.release.set()
    server.shutdown()
    server.server_close()
    thread.join(5)


def post(slack: FakeSlack) -> Any:
    client = web_client("xoxb-test")
    client.base_url = f"http://127.0.0.1:{slack.server_address[1]}/api/"
    client.timeout = CLIENT_TIMEOUT_SEC
    return _post_once_more(lambda: client.chat_postMessage(channel="C1", text="hi"))


@pytest.mark.parametrize("outcome", ["timeout", "truncate", "disconnect"])
def test_stored_post_with_a_broken_answer_is_posted_once(slack: FakeSlack, outcome: str) -> None:
    slack.plan = [outcome]

    reply = post(slack)

    assert reply["ts"] == slack.stored[0]["ts"]
    assert (slack.sends, slack.lookups, len(slack.stored)) == (1, 1, 1)


@pytest.mark.parametrize("outcome", ["lose_timeout", "lose_truncate", "lose_disconnect"])
def test_lost_post_is_sent_once_more(slack: FakeSlack, outcome: str) -> None:
    slack.plan = [outcome]

    reply = post(slack)

    assert reply["ts"] == slack.stored[0]["ts"]
    assert (slack.sends, len(slack.stored)) == (2, 1)


@pytest.mark.parametrize("outcome", ["timeout", "truncate", "disconnect"])
def test_stored_resend_with_a_broken_answer_is_posted_once(slack: FakeSlack, outcome: str) -> None:
    slack.plan = ["lose_timeout", outcome]

    reply = post(slack)

    assert reply["ts"] == slack.stored[0]["ts"]
    assert (slack.sends, slack.lookups, len(slack.stored)) == (2, 2, 1)


def test_rejected_post_is_not_looked_up(slack: FakeSlack) -> None:
    slack.plan = ["reject", "reject"]

    with pytest.raises(SlackApiError):
        post(slack)

    assert (slack.sends, slack.lookups, len(slack.stored)) == (2, 0, 0)
