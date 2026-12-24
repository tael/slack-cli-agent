"""Tests for the four real adapters in review_ports.py.

They satisfy the review/base.py Protocols (MessageLookupPort, TranscriptPort,
PermalinkPort, PublisherPort); before them the assembly layer could not wire the
review. Checks that each passes isinstance for its Protocol and absorbs the
signature differences of the Slack client, TranscriptBuilder and MessagePublisher.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from slack_sdk.errors import SlackClientError

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.observability.progress import ProgressCoordinator
from slack_cli_agent.review.base import (
    MessageLookupPort,
    PermalinkPort,
    PublisherPort,
    ReviewProgressPort,
    ReviewTarget,
    TranscriptPort,
)
from slack_cli_agent.slack.review_ports import (
    ReviewProgressDisplay,
    ReviewPublisher,
    SlackMessageLookup,
    SlackPermalinks,
    ThreadTranscriptPort,
)


class FakeSlackClient:

    def __init__(
        self,
        history_result: Mapping[str, Any] | None = None,
        history_exc: Exception | None = None,
        permalink_result: Mapping[str, Any] | None = None,
        permalink_exc: Exception | None = None,
    ) -> None:
        self.history_result = history_result or {"messages": []}
        self.history_exc = history_exc
        self.history_calls: list[dict[str, Any]] = []
        self.permalink_result = permalink_result or {}
        self.permalink_exc = permalink_exc
        self.permalink_calls: list[dict[str, Any]] = []
        self.replies_result: Mapping[str, Any] = {"messages": []}
        self.replies_exc: Exception | None = None
        self.replies_calls: list[dict[str, Any]] = []

    def conversations_history(self, **kwargs: Any) -> Mapping[str, Any]:
        self.history_calls.append(kwargs)
        if self.history_exc:
            raise self.history_exc
        return self.history_result

    def conversations_replies(self, **kwargs: Any) -> Mapping[str, Any]:
        self.replies_calls.append(kwargs)
        if self.replies_exc:
            raise self.replies_exc
        return self.replies_result

    def chat_getPermalink(self, **kwargs: Any) -> Mapping[str, Any]:
        self.permalink_calls.append(kwargs)
        if self.permalink_exc:
            raise self.permalink_exc
        return self.permalink_result


class FakeTranscriptBuilder:
    """Fake that only records call arguments. ThreadTranscriptPort is typed to take a
    real TranscriptBuilder; the test stands in with duck typing.
    """

    def __init__(self, result: str = "", exc: Exception | None = None) -> None:
        self.result = result
        self.exc = exc
        self.calls: list[tuple[Any, ...]] = []

    def thread_transcript(self, channel: str, thread_ts: str, before_ts: Any) -> str:
        self.calls.append((channel, thread_ts, before_ts))
        if self.exc:
            raise self.exc
        return self.result


class FakePublisher:
    """Declares rich keyword-only so that passing it positionally raises TypeError."""

    def __init__(self, result: str | None = "P1") -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    def post(self, channel: str, thread_ts: str, text: str, *, rich: bool) -> str | None:
        self.calls.append({"channel": channel, "thread_ts": thread_ts, "text": text, "rich": rich})
        return self.result




def test_slack_message_lookup_satisfies_protocol() -> None:
    client = FakeSlackClient()
    assert isinstance(SlackMessageLookup(client), MessageLookupPort)


def test_find_calls_slack_with_correct_args() -> None:
    msg = {"ts": "111.222", "text": "hi"}
    client = FakeSlackClient()
    client.replies_result = {"messages": [msg]}
    lookup = SlackMessageLookup(client)

    result = lookup.find("C1", "111.222")

    assert result == msg
    assert client.replies_calls == [{"channel": "C1", "ts": "111.222", "limit": 1}]


def test_find_uses_replies_so_thread_replies_are_found() -> None:
    """conversations.history does not return thread replies, and review emoji usually sit on replies."""
    client = FakeSlackClient()
    client.replies_result = {"messages": [{"ts": "1.0"}, {"ts": "111.222", "text": "답글"}]}
    lookup = SlackMessageLookup(client)

    assert lookup.find("C1", "111.222") == {"ts": "111.222", "text": "답글"}
    assert client.history_calls == []


def test_find_returns_none_when_messages_empty() -> None:
    client = FakeSlackClient()
    lookup = SlackMessageLookup(client)

    assert lookup.find("C1", "111.222") is None


def test_find_returns_none_when_messages_key_missing() -> None:
    client = FakeSlackClient()
    client.replies_result = {}
    lookup = SlackMessageLookup(client)

    assert lookup.find("C1", "111.222") is None


def test_find_returns_none_and_logs_on_exception(caplog: pytest.LogCaptureFixture) -> None:
    client = FakeSlackClient()
    client.replies_exc = SlackClientError("network fail")
    lookup = SlackMessageLookup(client)

    with caplog.at_level(logging.WARNING):
        result = lookup.find("C1", "111.222")

    assert result is None
    assert "network fail" in caplog.text




def test_thread_transcript_port_satisfies_protocol() -> None:
    builder = FakeTranscriptBuilder()
    assert isinstance(ThreadTranscriptPort(builder), TranscriptPort)


def test_transcript_delegates_with_before_ts_none() -> None:
    builder = FakeTranscriptBuilder(result="대화록 본문")
    port = ThreadTranscriptPort(builder)

    result = port.transcript("C1", "222.333")

    assert result == "대화록 본문"
    assert builder.calls == [("C1", "222.333", None)]


def test_transcript_returns_empty_and_logs_on_exception(caplog: pytest.LogCaptureFixture) -> None:
    builder = FakeTranscriptBuilder(exc=RuntimeError("boom"))
    port = ThreadTranscriptPort(builder)

    with caplog.at_level(logging.WARNING):
        result = port.transcript("C1", "222.333")

    assert result == ""
    assert "boom" in caplog.text




def test_slack_permalinks_satisfies_protocol() -> None:
    client = FakeSlackClient()
    assert isinstance(SlackPermalinks(client), PermalinkPort)


def test_permalink_returns_value_from_response() -> None:
    client = FakeSlackClient(permalink_result={"permalink": "https://slack.example/x"})
    port = SlackPermalinks(client)

    result = port.permalink("C1", "333.444")

    assert result == "https://slack.example/x"
    assert client.permalink_calls == [{"channel": "C1", "message_ts": "333.444"}]


def test_permalink_returns_empty_string_on_exception() -> None:
    client = FakeSlackClient(permalink_exc=SlackClientError("no perm"))
    port = SlackPermalinks(client)

    assert port.permalink("C1", "333.444") == ""


def test_permalink_returns_empty_string_when_missing() -> None:
    client = FakeSlackClient(permalink_result={})
    port = SlackPermalinks(client)

    assert port.permalink("C1", "333.444") == ""




def test_review_publisher_satisfies_protocol() -> None:
    publisher = FakePublisher()
    assert isinstance(ReviewPublisher(publisher), PublisherPort)


def test_post_converts_none_thread_ts_to_empty_string() -> None:
    publisher = FakePublisher()
    port = ReviewPublisher(publisher)

    port.post("C1", None, "본문", rich=True)

    assert publisher.calls == [{"channel": "C1", "thread_ts": "", "text": "본문", "rich": True}]


def test_post_passes_rich_as_keyword() -> None:
    publisher = FakePublisher()
    port = ReviewPublisher(publisher)

    port.post("C1", "999.000", "본문", rich=False)

    assert publisher.calls[0]["rich"] is False


def test_post_returns_publisher_result_as_is() -> None:
    publisher = FakePublisher(result=None)
    port = ReviewPublisher(publisher)

    assert port.post("C1", "999.000", "본문", rich=True) is None

    publisher2 = FakePublisher(result="P42")
    port2 = ReviewPublisher(publisher2)
    assert port2.post("C1", "999.000", "본문", rich=True) == "P42"


class TestProgressDisplayAdapter:
    """Progress shows on the original thread where the user reacted, not the troubleshooting channel that receives
    results.
    """

    def _coordinator(self, tmp_path: Path, sink: Any) -> ProgressCoordinator:
        return ProgressCoordinator(
            settings=RuntimeSettings(),
            sink_factory=lambda channel, thread_ts, user: sink,
            log_dir=tmp_path,
        )

    def test_satisfies_protocol(self, tmp_path: Path) -> None:
        display_mark = ReviewProgressDisplay(
            self._coordinator(tmp_path, _collect_sink()), _channels(progress=True)
        )
        assert isinstance(display_mark, ReviewProgressPort)

    def test_a_channel_with_progress_on_provides_a_log_path_and_opens_the_display(self, tmp_path: Path) -> None:
        sink = _collect_sink()
        display_mark = ReviewProgressDisplay(self._coordinator(tmp_path, sink), _channels(progress=True))
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True)
        with display_mark.display(target, "100.0") as path:
            assert path is not None
            assert path.parent == tmp_path
        assert sink.close_done.wait(5.0)
        assert sink.opened == 1
        assert sink.closed == 1

    def test_a_channel_with_progress_off_starts_nothing(self, tmp_path: Path) -> None:
        sink = _collect_sink()
        display_mark = ReviewProgressDisplay(self._coordinator(tmp_path, sink), _channels(progress=False))
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True)
        with display_mark.display(target, "100.0") as path:
            assert path is None
        assert sink.opened == 0

    def test_display_mark_attaches_to_the_original_thread(self, tmp_path: Path) -> None:
        received_args: list[tuple[str, str, str]] = []

        def recording_sink(channel: str, thread_ts: str, user: str) -> _collect_sink:
            received_args.append((channel, thread_ts, user))
            return _collect_sink()

        coordinator = ProgressCoordinator(
            settings=RuntimeSettings(),
            sink_factory=recording_sink,
            log_dir=tmp_path,
        )
        display_mark = ReviewProgressDisplay(coordinator, _channels(progress=True))
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True)
        with display_mark.display(target, "100.0"):
            pass
        assert received_args == [("C1", "100.0", "U2")]


class _collect_sink:
    def __init__(self) -> None:
        self.opened = 0
        self.closed = 0
        self.lines: list[str] = []
        self.close_done = threading.Event()

    def open(self, text: str) -> None:
        self.opened += 1

    def append(self, lines: Any) -> None:
        self.lines.extend(lines)

    def close(self) -> None:
        self.closed += 1
        self.close_done.set()


class _channels:
    def __init__(self, *, progress: bool) -> None:
        self._config = ChannelConfig(channel_id="C1", name="채널", progress=progress)

    def get(self, channel: str) -> ChannelConfig | None:
        return self._config
