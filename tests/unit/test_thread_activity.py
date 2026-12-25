"""SlackThreadActivity — the two reads the watch pre-post duplicate check needs."""

from __future__ import annotations

from typing import Any

from identity_support import UserIdIdentity
from slack_replies_support import ThreadRepliesClient

from slack_cli_agent.slack.thread_activity import SlackThreadActivity


class FakeTranscript:
    def __init__(self, body: str = "옮긴 대화") -> None:
        self.body = body
        self.calls: list[dict[str, Any]] = []

    def thread_transcript(
        self, channel: str, thread_ts: str, before_ts: Any, after_ts: Any = None,
    ) -> str:
        self.calls.append(
            {"channel": channel, "thread_ts": thread_ts,
             "before_ts": before_ts, "after_ts": after_ts}
        )
        return self.body


class FakeClient:
    def __init__(self, pages: list[dict[str, Any]] | None = None) -> None:
        # each entry is one conversations_replies response
        self.pages = pages or [{"messages": []}]
        self.calls: list[dict[str, Any]] = []
        self.raise_on_call = False

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        if self.raise_on_call:
            raise RuntimeError("조회 실패")
        self.calls.append(kwargs)
        return self.pages[min(len(self.calls) - 1, len(self.pages) - 1)]


class FakeSettings:
    history_max_msgs = 100
    history_max_pages = 3


def _activity(client: Any, transcript: FakeTranscript | None = None) -> SlackThreadActivity:
    return SlackThreadActivity(
        client=client,
        identity=UserIdIdentity("U_BOT"),
        transcript=transcript or FakeTranscript(),  # type: ignore[arg-type]
        settings=FakeSettings(),  # type: ignore[arg-type]
    )


class TestRepliedSince:
    def test_true_if_bot_posted_after_since(self) -> None:
        client = FakeClient([{"messages": [
            {"user": "U_HUMAN", "ts": "100.0"},
            {"user": "U_BOT", "ts": "150.0"},
        ]}])
        assert _activity(client).replied_since("C", "90.0", since=120.0) is True

    def test_bot_reply_before_since_is_false(self) -> None:
        client = FakeClient([{"messages": [
            {"user": "U_BOT", "ts": "110.0"},
        ]}])
        assert _activity(client).replied_since("C", "90.0", since=120.0) is False

    def test_even_after_since_it_is_false_if_it_is_anothers_reply(self) -> None:
        client = FakeClient([{"messages": [
            {"user": "U_HUMAN", "ts": "200.0"},
            {"user": "U_OTHERBOT", "ts": "210.0"},
        ]}])
        assert _activity(client).replied_since("C", "90.0", since=120.0) is False

    def test_follows_to_the_next_page_and_sees_the_latest_bot_reply(self) -> None:
        client = FakeClient([
            {"messages": [{"user": "U_HUMAN", "ts": "100.0"}],
             "has_more": True, "response_metadata": {"next_cursor": "c2"}},
            {"messages": [{"user": "U_BOT", "ts": "300.0"}]},
        ])
        assert _activity(client).replied_since("C", "90.0", since=120.0) is True
        assert client.calls[1]["oldest"] == "100.0"
        assert "cursor" not in client.calls[1]

    def test_sees_the_newest_bot_reply_in_a_thread_longer_than_the_page_bound(self) -> None:
        thread = [{"user": "U_HUMAN", "ts": "1000.000000"}]
        thread += [{"user": "U_HUMAN", "ts": f"{1001 + i}.000000"} for i in range(449)]
        thread.append({"user": "U_BOT", "ts": "5000.000000"})
        client = ThreadRepliesClient(thread)
        assert _activity(client).replied_since("C", "1000.000000", since=4000.0) is True

    def test_a_bot_reply_on_a_page_boundary_is_found(self) -> None:
        thread = [{"user": "U_HUMAN", "ts": "1000.000000"}]
        thread += [{"user": "U_HUMAN", "ts": f"{1001 + i}.000000"} for i in range(150)]
        thread[101] = {"user": "U_BOT", "ts": thread[101]["ts"]}
        client = ThreadRepliesClient(thread)
        assert _activity(client).replied_since("C", "1000.000000", since=1001.0) is True

    def test_a_lookup_failure_keeps_the_report_alive_as_false(self) -> None:
        client = FakeClient()
        client.raise_on_call = True
        assert _activity(client).replied_since("C", "90.0", since=120.0) is False

    def test_bad_ts_is_skipped(self) -> None:
        client = FakeClient([{"messages": [{"user": "U_BOT", "ts": "없음"}]}])
        assert _activity(client).replied_since("C", "90.0", since=120.0) is False


class TestTranscriptSince:
    def test_moves_only_after_registration_without_an_upper_bound(self) -> None:
        tb = FakeTranscript("보고 뒤 대화")
        out = _activity(FakeClient(), tb).transcript_since("C", "90.0", since=95.0)
        assert out == "보고 뒤 대화"
        assert tb.calls[0] == {
            "channel": "C", "thread_ts": "90.0", "before_ts": None, "after_ts": 95.0,
        }
