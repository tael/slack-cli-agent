from __future__ import annotations

from typing import Any

from slack_sdk.errors import SlackClientError

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.reliability.ports import HistoryReader as HistoryReaderPort
from slack_cli_agent.slack.history import HistoryReader
from slack_cli_agent.slack.history_port import SlackHistoryPort


class FakeWebClient:

    def __init__(self) -> None:
        self.history_calls: list[dict[str, Any]] = []
        self.replies_calls: list[dict[str, Any]] = []
        self._history_responses: list[dict[str, Any]] = []
        self._replies_response: dict[str, Any] = {"messages": []}
        self._replies_exception: Exception | None = None

    def queue_history(self, response: dict[str, Any]) -> None:
        self._history_responses.append(response)

    def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        self.history_calls.append(kwargs)
        return self._history_responses.pop(0)

    def set_replies_response(self, response: dict[str, Any]) -> None:
        self._replies_response = response

    def raise_on_replies(self, exc: Exception) -> None:
        self._replies_exception = exc

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        self.replies_calls.append(kwargs)
        if self._replies_exception is not None:
            raise self._replies_exception
        return self._replies_response


def _make_port(client: FakeWebClient) -> SlackHistoryPort:
    settings = RuntimeSettings()
    real_reader = HistoryReader(client, settings, clock=lambda: 0.0, sleep=lambda _s: None)
    return SlackHistoryPort(real_reader, client)


def test_isinstance_satisfies_reliability_protocol() -> None:
    client = FakeWebClient()
    port = _make_port(client)
    assert isinstance(port, HistoryReaderPort)


def test_read_history_converts_float_oldest_to_six_decimal_string() -> None:
    client = FakeWebClient()
    client.queue_history({"ok": True, "messages": [{"ts": "1.0"}]})
    port = _make_port(client)

    # Chosen so that Python str() could yield 7 decimal places.
    oldest = 1700000000.1234567

    port.read_history("C123", oldest, 10)

    assert len(client.history_calls) == 1
    sent_oldest = client.history_calls[0]["oldest"]
    assert sent_oldest == "1700000000.123457"
    # Exactly 6 decimals required: with 7 Slack silently returns an empty list.
    decimals = sent_oldest.split(".")[1]
    assert len(decimals) == 6


def test_read_history_returns_list_on_success() -> None:
    client = FakeWebClient()
    messages = [{"ts": "1.0", "text": "hello"}]
    client.queue_history({"ok": True, "messages": messages})
    port = _make_port(client)

    result = port.read_history("C123", 1700000000.0, 10)

    assert result == messages


def test_read_history_returns_none_when_unavailable_not_exception() -> None:
    client = FakeWebClient()
    settings = RuntimeSettings()
    # Every window read is empty while the confirm read returns an in-range message,
    # so the real reader raises HistoryUnavailable.
    client.queue_history({"ok": True, "messages": []})
    client.queue_history({"ok": True, "messages": [{"ts": "1700000500.000000"}]})
    for _ in range(settings.history_read_tries - 1):
        client.queue_history({"ok": True, "messages": []})
    port = _make_port(client)

    result = port.read_history("C123", 1700000000.0, 10)

    assert result is None


def test_read_history_returns_empty_list_for_a_quiet_channel() -> None:
    """A quiet channel yields [], not None: None would put it in endless catch-up retries."""
    client = FakeWebClient()
    settings = RuntimeSettings()
    client.queue_history({"ok": True, "messages": []})
    client.queue_history({"ok": True, "messages": [{"ts": "1600000000.000000"}]})
    for _ in range(settings.history_read_tries - 1):
        client.queue_history({"ok": True, "messages": []})
    port = _make_port(client)

    assert port.read_history("C123", 1700000000.0, 10) == []


def test_read_history_none_is_distinguishable_from_actual_empty() -> None:
    empty_client = FakeWebClient()
    empty_client.queue_history({"ok": True, "messages": []})
    empty_client._history_responses = [{"ok": True, "messages": []}]
# The real read_history needs non-empty messages to succeed on the first try,
# so a stub reader returns [] directly.

    class EmptyResultReader:
        def slack_ts(self, value: Any) -> str:
            return f"{float(value):.6f}"

        def read_history(self, channel: str, oldest: str, limit: int) -> list[dict[str, Any]]:
            return []

        def wait_history_slot(self) -> None:
            return None

    port = SlackHistoryPort(EmptyResultReader(), empty_client)
    result = port.read_history("C123", 1700000000.0, 10)

    assert result == []
    assert result is not None


def test_read_thread_returns_messages_from_conversations_replies() -> None:
    client = FakeWebClient()
    messages = [{"ts": "1.0"}, {"ts": "2.0"}]
    client.set_replies_response({"ok": True, "messages": messages})
    port = _make_port(client)

    result = port.read_thread("C123", "1700000000.000000", 20)

    assert result == messages
    assert client.replies_calls[0]["channel"] == "C123"
    assert client.replies_calls[0]["ts"] == "1700000000.000000"
    assert client.replies_calls[0]["limit"] == 20


def test_read_thread_swallows_any_exception_and_returns_empty_list() -> None:
    client = FakeWebClient()
    client.raise_on_replies(SlackClientError("네트워크 오류"))
    port = _make_port(client)

    result = port.read_thread("C123", "1700000000.000000", 20)

    assert result == []


def test_read_thread_calls_wait_history_slot_before_replies() -> None:
    client = FakeWebClient()
    client.set_replies_response({"ok": True, "messages": []})
    settings = RuntimeSettings()
    real_reader = HistoryReader(client, settings, clock=lambda: 0.0, sleep=lambda _s: None)

    calls: list[str] = []
    original_wait = real_reader.wait_history_slot

    def tracking_wait() -> None:
        calls.append("wait")
        original_wait()

    real_reader.wait_history_slot = tracking_wait  # type: ignore[method-assign]

    port = SlackHistoryPort(real_reader, client)
    port.read_thread("C123", "1700000000.000000", 20)

    assert calls == ["wait"]
    assert len(client.replies_calls) == 1


class PagedRepliesClient(FakeWebClient):

    def __init__(self, pages: list[list[dict[str, Any]]]) -> None:
        super().__init__()
        self._pages = pages

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        self.replies_calls.append(kwargs)
        index = int(kwargs.get("cursor") or 0)
        more = index + 1 < len(self._pages)
        resp: dict[str, Any] = {"ok": True, "messages": self._pages[index], "has_more": more}
        if more:
            resp["response_metadata"] = {"next_cursor": str(index + 1)}
        return resp


def test_read_thread_reads_one_page_with_limit_as_total_cap() -> None:
    pages = [[{"ts": f"{p}.{i}"} for i in range(2)] for p in range(3)]
    client = PagedRepliesClient(pages)
    port = _make_port(client)

    result = port.read_thread("C123", "1700000000.000000", 2)

    assert [m["ts"] for m in result] == ["0.0", "0.1"]
    assert len(client.replies_calls) == 1
    assert "cursor" not in client.replies_calls[0]


def test_read_full_thread_follows_next_cursor_to_the_last_page() -> None:
    pages = [[{"ts": f"{p}.{i}"} for i in range(2)] for p in range(3)]
    client = PagedRepliesClient(pages)
    port = _make_port(client)

    result = port.read_full_thread("C123", "1700000000.000000", 2)

    assert result is not None
    assert [m["ts"] for m in result] == ["0.0", "0.1", "1.0", "1.1", "2.0", "2.1"]
    assert len(client.replies_calls) == 3
    assert "cursor" not in client.replies_calls[0]
    assert client.replies_calls[1]["cursor"] == "1"
    assert all(c["limit"] == 2 for c in client.replies_calls)


def test_read_full_thread_drops_parent_repeated_on_later_pages() -> None:
    parent = {"ts": "1700000000.000000", "user": "U1"}
    pages = [[parent, {"ts": "1700000001.0"}], [parent, {"ts": "1700000002.0"}]]
    client = PagedRepliesClient(pages)
    port = _make_port(client)

    result = port.read_full_thread("C123", "1700000000.000000", 2)

    assert result is not None
    assert [m["ts"] for m in result] == ["1700000000.000000", "1700000001.0", "1700000002.0"]


def test_read_full_thread_sorts_newest_first_pages_oldest_first() -> None:
    parent = {"ts": "1700000000.000000"}
    pages = [
        [parent, {"ts": "1700000030.0"}, {"ts": "1700000020.0"}],
        [parent, {"ts": "1700000010.0"}],
    ]
    client = PagedRepliesClient(pages)
    port = _make_port(client)

    result = port.read_full_thread("C123", "1700000000.000000", 2)

    assert result is not None
    assert [m["ts"] for m in result] == [
        "1700000000.000000", "1700000010.0", "1700000020.0", "1700000030.0",
    ]


def test_read_full_thread_returns_none_when_a_later_page_fails() -> None:

    class FailsOnSecondPage(PagedRepliesClient):
        def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs.get("cursor"):
                raise SlackClientError("두 번째 페이지 실패")
            return super().conversations_replies(**kwargs)

    client = FailsOnSecondPage([[{"ts": "1.0"}], [{"ts": "2.0"}]])
    port = _make_port(client)

    assert port.read_full_thread("C123", "1700000000.000000", 1) is None


def test_read_full_thread_returns_none_when_page_cap_is_hit() -> None:
    pages = [[{"ts": f"{p}.0"}] for p in range(5)]
    client = PagedRepliesClient(pages)
    settings = RuntimeSettings()
    reader = HistoryReader(client, settings, clock=lambda: 0.0, sleep=lambda _s: None)
    port = SlackHistoryPort(reader, client, max_pages=3)

    assert port.read_full_thread("C123", "1700000000.000000", 1) is None
    assert len(client.replies_calls) == 3
