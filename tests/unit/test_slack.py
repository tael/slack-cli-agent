from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from context_support import required_context
from identity_support import fake_identity

from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.errors import ConfigError, HistoryUnavailable, PartialPostError, SlackError
from slack_cli_agent.guard.watch import WATCH_MARK_EMOJI
from slack_cli_agent.observability.notices import NoticeCatalog
from slack_cli_agent.render.blocks import BlockBuilder
from slack_cli_agent.render.markdown import MarkdownConverter
from slack_cli_agent.render.splitter import ContentSplitter
from slack_cli_agent.render.verifier import SplitVerifier
from slack_cli_agent.review.base import ReactionPort
from slack_cli_agent.slack.attachments import AttachmentStore, DownloadResult
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.gateway import SlackGateway
from slack_cli_agent.slack.history import HistoryReader
from slack_cli_agent.slack.listener import EventListener
from slack_cli_agent.slack.publisher import MessagePublisher
from slack_cli_agent.slack.reactions import (
    FORMAT_REVIEW_EMOJI,
    POSTMORTEM_EMOJI,
    SILENT_MARK_EMOJI,
    STALE_ON_SETTLE,
    UNFINISHED_EMOJI,
    ReactionMarker,
)
from slack_cli_agent.slack.transcript import CurrentMessage, TranscriptBuilder


class FakeWebClient:
    """Records every call and pops one queued response per call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._history_responses: list[dict] = []
        self._post_responses: list[Any] = []
        self._update_responses: list[Any] = []
        self.reaction_add_calls: list[tuple[str, str, str]] = []
        self.reaction_remove_calls: list[tuple[str, str, str]] = []
        self._raise_on_reaction_add: set[str] = set()
        self._replies_response: dict = {"messages": []}
        self.auth_test_response: dict = {"team": "", "user": ""}
        self._upload_responses: list[Any] = []

    def auth_test(self) -> dict:
        return self.auth_test_response

    def queue_history(self, response: dict) -> None:
        self._history_responses.append(response)

    def conversations_history(self, **kwargs):
        self.calls.append(("conversations_history", kwargs))
        return self._history_responses.pop(0)

    def conversations_replies(self, **kwargs):
        self.calls.append(("conversations_replies", kwargs))
        return self._replies_response

    def set_replies_response(self, response: dict) -> None:
        self._replies_response = response

    def queue_post(self, response: Any) -> None:
        self._post_responses.append(response)

    def chat_postMessage(self, **kwargs):
        self.calls.append(("chat_postMessage", kwargs))
        result = self._post_responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def queue_update(self, response: Any) -> None:
        self._update_responses.append(response)

    def chat_update(self, **kwargs):
        self.calls.append(("chat_update", kwargs))
        result = self._update_responses.pop(0) if self._update_responses else {"ok": True}
        if isinstance(result, Exception):
            raise result
        return result

    def queue_upload(self, response: Any) -> None:
        self._upload_responses.append(response)

    def files_upload_v2(self, **kwargs):
        self.calls.append(("files_upload_v2", kwargs))
        result = self._upload_responses.pop(0) if self._upload_responses else {"ok": True}
        if isinstance(result, Exception):
            raise result
        return result

    def reactions_add(self, *, channel, timestamp, name):
        if name in self._raise_on_reaction_add:
            raise RuntimeError("boom")
        self.reaction_add_calls.append((channel, timestamp, name))

    def reactions_remove(self, *, channel, timestamp, name):
        self.reaction_remove_calls.append((channel, timestamp, name))


class SlackApiError(Exception):
    def __init__(self, error: str, errors: list[str] | None = None) -> None:
        super().__init__(error)
        # The real payload carries the reason in errors[]; that is how the block-count limit is told apart.
        self.response: dict[str, Any] = {"ok": False, "error": error}
        if errors is not None:
            self.response["errors"] = errors
            self.response["response_metadata"] = {"messages": [f"[ERROR] {e}" for e in errors]}


BLOCK_LIMIT_ERRORS = ["no more than 50 items allowed [json-pointer:/blocks]"]




class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, sec: float) -> None:
        self.sleeps.append(sec)
        self.now += sec


@pytest.fixture
def settings() -> RuntimeSettings:
    return RuntimeSettings()


class TestHistoryReader:
    def test_slack_ts_is_pinned_to_6_decimal_places(self, settings: RuntimeSettings) -> None:
        """A Slack ts carries 6 decimals, so a 7-digit input must be truncated."""
        client = FakeWebClient()
        reader = HistoryReader(client, settings)
        assert reader.slack_ts(1788253544.4080493) == "1788253544.408049"
        assert reader.slack_ts("1788253544.408049") == "1788253544.408049"

    def test_sleeps_the_shortfall_if_consecutive_call_interval_is_below_minimum(
        self, settings: RuntimeSettings
    ) -> None:
        client = FakeWebClient()
        clock = FakeClock(start=100.0)
        reader = HistoryReader(client, settings, clock=clock.time, sleep=clock.sleep)
        reader.wait_history_slot()
        assert clock.sleeps == []
        clock.now = 100.5  # 0.5s after the previous call, short of the 2.0s minimum interval
        reader.wait_history_slot()
        assert clock.sleeps == [pytest.approx(1.5)]

    def test_retries_on_empty_response_and_returns_the_one_that_was_filled_at_least_once(
        self, settings: RuntimeSettings
    ) -> None:
        client = FakeWebClient()
        client.queue_history({"ok": True, "messages": []})
        client.queue_history({"ok": True, "messages": [{"ts": "1", "text": "hi"}]})
        clock = FakeClock()
        reader = HistoryReader(client, settings, clock=clock.time, sleep=clock.sleep)
        msgs = reader.read_history("C1", "0.000000", 40)
        assert msgs == [{"ts": "1", "text": "hi"}]
        idle_times = sum(1 for seconds in clock.sleeps if seconds == pytest.approx(settings.history_read_pause_sec))
        assert idle_times >= 1

    def test_raises_an_unjudgeable_exception_if_all_are_empty_but_messages_exist_in_the_span(
        self, settings: RuntimeSettings
    ) -> None:
        """An all-empty windowed read is shaped like a 7-decimal oldest, so unavailability must be explicit."""
        client = FakeWebClient()
        for _ in range(settings.history_read_tries):
            client.queue_history({"ok": True, "messages": []})
        # Unwindowed confirm read: a message newer than oldest=100 really exists
        client.queue_history({"ok": True, "messages": [{"ts": "150.000000"}]})
        clock = FakeClock()
        reader = HistoryReader(client, settings, clock=clock.time, sleep=clock.sleep)
        with pytest.raises(HistoryUnavailable):
            reader.read_history("C1", "100.000000", 40)
        assert len(client.calls) == settings.history_read_tries + 1

    def test_confirmation_lookup_returns_an_empty_list_when_the_latest_message_is_older_than_the_span(
        self, settings: RuntimeSettings
    ) -> None:
        client = FakeWebClient()
        for _ in range(settings.history_read_tries):
            client.queue_history({"ok": True, "messages": []})
        client.queue_history({"ok": True, "messages": [{"ts": "50.000000"}]})
        clock = FakeClock()
        reader = HistoryReader(client, settings, clock=clock.time, sleep=clock.sleep)
        assert reader.read_history("C1", "100.000000", 40) == []
        # The confirm read must omit oldest, or the same empty list comes back
        assert "oldest" not in client.calls[-1][1]

    def test_leaves_it_undecidable_when_confirmation_lookup_fails(
        self, settings: RuntimeSettings
    ) -> None:
        client = FakeWebClient()
        for _ in range(settings.history_read_tries):
            client.queue_history({"ok": True, "messages": []})
        client.queue_history({"ok": True, "messages": []})
        clock = FakeClock()
        reader = HistoryReader(client, settings, clock=clock.time, sleep=clock.sleep)
        with pytest.raises(HistoryUnavailable):
            reader.read_history("C1", "0.000000", 40)
        assert len(client.calls) == settings.history_read_tries + 1

    def test_latest_post_older_than_window_means_quiet_channel_and_gives_empty_list(
        self, settings: RuntimeSettings
    ) -> None:
        """A channel whose latest message predates the window used to be reported as undecidable."""
        client = FakeWebClient()
        for _ in range(settings.history_read_tries):
            client.queue_history({"ok": True, "messages": []})
        client.queue_history({"ok": True, "messages": [{"ts": "1792637775.380219"}]})
        clock = FakeClock()
        reader = HistoryReader(client, settings, clock=clock.time, sleep=clock.sleep)
        assert reader.read_history("C1", "1793615645.000000", 40) == []
        assert "oldest" not in client.calls[-1][1]

    def test_latest_post_inside_window_but_empty_result_is_still_undeterminable(
        self, settings: RuntimeSettings
    ) -> None:
        client = FakeWebClient()
        for _ in range(settings.history_read_tries):
            client.queue_history({"ok": True, "messages": []})
        client.queue_history({"ok": True, "messages": [{"ts": "1794220000.000000"}]})
        clock = FakeClock()
        reader = HistoryReader(client, settings, clock=clock.time, sleep=clock.sleep)
        with pytest.raises(HistoryUnavailable):
            reader.read_history("C1", "1793615645.000000", 40)

    def test_a_window_over_one_page_continues_reading_by_cursor_from_the_latest(
        self, settings: RuntimeSettings
    ) -> None:
        """With only oldest given, Slack returns the window's oldest page and recent posts are lost."""
        client = FakeWebClient()
        client.queue_history({
            "ok": True, "messages": [{"ts": "300.000000"}, {"ts": "250.000000"}],
            "has_more": True, "response_metadata": {"next_cursor": "c2"},
        })
        client.queue_history({"ok": True, "messages": [{"ts": "150.000000"}], "has_more": False})
        clock = FakeClock()
        clock.now = 400.0
        reader = HistoryReader(client, settings, clock=clock.time, sleep=clock.sleep)
        msgs = reader.read_history("C1", "100.000000", 2)
        assert [m["ts"] for m in msgs] == ["300.000000", "250.000000", "150.000000"]
        first, second = client.calls[0][1], client.calls[1][1]
        assert first["latest"] == "400.000000" and "cursor" not in first
        assert second["cursor"] == "c2" and second["latest"] == "400.000000"

    def test_stops_at_the_page_upper_bound(self, settings: RuntimeSettings) -> None:
        client = FakeWebClient()
        for i in range(settings.history_max_pages + 2):
            client.queue_history({
                "ok": True, "messages": [{"ts": f"{200 + i}.000000"}],
                "has_more": True, "response_metadata": {"next_cursor": f"c{i}"},
            })
        clock = FakeClock()
        reader = HistoryReader(client, settings, clock=clock.time, sleep=clock.sleep)
        assert len(reader.read_history("C1", "100.000000", 1)) == settings.history_max_pages
        assert len(client.calls) == settings.history_max_pages




class TestReactionMarker:
    def test_add_failure_passes_silently(self) -> None:
        client = FakeWebClient()
        client._raise_on_reaction_add.add("eyes")
        marker = ReactionMarker(client)
        marker.mark_processing("C1", "1.0")  # must not raise
        assert client.reaction_add_calls == []

    def test_satisfies_reaction_port(self) -> None:
        """Review calls clear_processing through this object, and a missing method only fails at runtime."""
        assert isinstance(ReactionMarker(FakeWebClient()), ReactionPort)

    def test_clear_processing_removes_eyes_marker(self) -> None:
        client = FakeWebClient()
        marker = ReactionMarker(client)
        marker.clear_processing("C1", "1.0")
        assert client.reaction_remove_calls == [("C1", "1.0", "eyes")]

    def test_clear_waiting_removes_hourglass_marker(self) -> None:
        client = FakeWebClient()
        marker = ReactionMarker(client)
        marker.clear_waiting("C1", "1.0")
        assert client.reaction_remove_calls == [("C1", "1.0", "hourglass")]

    def test_mark_done_removes_the_incomplete_marker_and_adds_a_check(self) -> None:
        client = FakeWebClient()
        marker = ReactionMarker(client)
        marker.mark_done("C1", "1.0")
        removed = {name for _, _, name in client.reaction_remove_calls}
        assert removed == set(STALE_ON_SETTLE)
        assert client.reaction_add_calls == [("C1", "1.0", "white_check_mark")]

    def test_mark_silent_removes_eyes_and_adds_zipper(self) -> None:
        client = FakeWebClient()
        marker = ReactionMarker(client)
        marker.mark_silent("C1", "1.0")
        assert client.reaction_add_calls == [("C1", "1.0", SILENT_MARK_EMOJI)]

    def test_mark_resolved_like_removes_all_incomplete_markers_and_adds_a_new_marker(self) -> None:
        client = FakeWebClient()
        marker = ReactionMarker(client)
        marker.mark_resolved_like("C1", "1.0", "white_check_mark")
        removed = {name for _, _, name in client.reaction_remove_calls}
        assert removed == set(STALE_ON_SETTLE)
        assert client.reaction_add_calls == [("C1", "1.0", "white_check_mark")]

    def test_already_handled_true_only_with_done_marker(self) -> None:
        marker = ReactionMarker(FakeWebClient())
        done_msg = {"reactions": [{"name": "white_check_mark"}]}
        unfinished_msg = {"reactions": [{"name": "eyes"}]}
        assert marker.already_handled(done_msg) is True
        assert marker.already_handled(unfinished_msg) is False
        assert marker.already_handled({}) is False




@pytest.fixture
def block_builder() -> BlockBuilder:
    return BlockBuilder(bot_display_name="테스트봇")


@pytest.fixture
def splitter(settings: RuntimeSettings, block_builder: BlockBuilder) -> ContentSplitter:
    return ContentSplitter(settings, block_builder)


@pytest.fixture
def verifier(settings: RuntimeSettings) -> SplitVerifier:
    return SplitVerifier(settings)


@pytest.fixture
def markdown() -> MarkdownConverter:
    return MarkdownConverter()


def make_publisher(
    client: FakeWebClient,
    settings: RuntimeSettings,
    markdown: MarkdownConverter,
    splitter: ContentSplitter,
    verifier: SplitVerifier,
    block_builder: BlockBuilder,
    audit: list | None = None,
) -> MessagePublisher:
    sink = None
    if audit is not None:
        def sink(**fields):
            audit.append(fields)
    return MessagePublisher(
        client=client,
        settings=settings,
        markdown=markdown,
        splitter=splitter,
        verifier=verifier,
        blocks=block_builder,
        bot_display_name="테스트봇",
        audit=sink,
    )


class fence_splitting_splitter(ContentSplitter):
    """Cuts at the opening fence so the split is damaged."""

    def split_for_blocks(self, text: str, limit: int | None = None) -> list[str]:
        head, _, tail = text.partition("\n```\n")
        return [head, tail] if tail else [text.rsplit("\n```", 1)[0]]


class TestMessagePublisher:
    def test_plain_channel_is_downgraded_to_mrkdwn_and_posted_in_the_thread(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        parent_ts = pub.post("C1", "100.0", "**굵게**", rich=False)
        # A channel post returns the thread parent ts; res["ts"] is used only when parent_ts was None (DM)
        assert parent_ts == "100.0"
        kind, kwargs = client.calls[0]
        assert kind == "chat_postMessage"
        assert kwargs["text"] == "*굵게*"
        assert kwargs["thread_ts"] == "100.0"
        assert "blocks" not in kwargs

    def test_post_receipt_holds_posted_message_ts_not_thread_parent(
        self, settings, markdown, verifier, block_builder
    ) -> None:
        """Storing the parent ts as the reply ts makes a parent-targeted review pick the wrong reply."""

        class two_pieces(ContentSplitter):
            def chunk(self, text: str, size: int | None = None) -> list[str]:
                return ["앞 조각", "뒤 조각"]

        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        client.queue_post({"ts": "222.000000"})
        pub = make_publisher(
            client, settings, markdown, two_pieces(settings, block_builder), verifier, block_builder
        )
        receipt = pub.post_receipt("C1", "100.0", "본문", rich=False)
        assert receipt is not None
        assert receipt.parent_ts == "100.0"
        assert receipt.message_ts == ("111.000000", "222.000000")

    def test_post_receipt_holds_actual_post_body_without_csv(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        """Recording the raw body would let a correction revive the csv that was pulled out into a file."""
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        receipt = pub.post_receipt("C1", "100.0", "표\n\n```csv\na,b\n1,2\n```", rich=True)
        assert receipt is not None
        assert "a,b" not in receipt.body
        assert "csv_1.csv" in receipt.body

    def test_dm_post_receipt_first_message_equals_thread_parent(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        receipt = pub.post_receipt("D1", "100.0", "안녕", rich=False)
        assert receipt is not None
        assert receipt.parent_ts == "111.000000"
        assert receipt.message_ts == ("111.000000",)

    def test_posting_to_channel_without_thread_returns_ts_of_first_fragment(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        """An empty thread_ts leaves no ts to return and later chunks land at top level, not in a thread."""
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        client.queue_post({"ts": "222.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        parent_ts = pub.post("C1", "", "본문", rich=False)
        assert parent_ts == "111.000000"
        assert "thread_ts" not in client.calls[0][1]

    def test_dm_not_folded_into_thread(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        pub.post("D1", "100.0", "안녕", rich=False)
        _, kwargs = client.calls[0]
        assert "thread_ts" not in kwargs

    def test_flat_channel_posts_directly_to_channel_not_folded_into_thread(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        parent_ts = pub.post("C1", "100.0", "본문", rich=False, flat=True)
        _, kwargs = client.calls[0]
        assert "thread_ts" not in kwargs
        assert parent_ts == "111.000000"

    def test_non_flat_still_folds_into_thread(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        pub.post("C1", "100.0", "본문", rich=False, flat=False)
        _, kwargs = client.calls[0]
        assert kwargs["thread_ts"] == "100.0"

    def test_broadcast_sends_thread_reply_to_channel_too(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        pub.post("C1", "100.0", "본문", rich=False, broadcast=True)
        _, kwargs = client.calls[0]
        assert kwargs["thread_ts"] == "100.0"
        assert kwargs["reply_broadcast"] is True

    def test_broadcast_is_off_by_default(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        pub.post("C1", "100.0", "본문", rich=False)
        _, kwargs = client.calls[0]
        assert "reply_broadcast" not in kwargs

    def test_broadcast_without_thread_adds_no_flag(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        pub.post("C1", "100.0", "본문", rich=False, flat=True, broadcast=True)
        _, kwargs = client.calls[0]
        assert "reply_broadcast" not in kwargs

    def test_csv_code_block_uploaded_as_bom_file_instead_of_body(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        body = "집계입니다:\n```csv\n이름,수량\n김,3\n```"
        pub.post("C1", "100.0", body, rich=False)
        posted = client.calls[0][1]["text"]
        assert "```" not in posted
        assert "파일" in posted
        uploads = [k for k in client.calls if k[0] == "files_upload_v2"]
        assert len(uploads) == 1
        up = uploads[0][1]
        assert up["filename"].endswith(".csv")
        assert up["thread_ts"] == "100.0"
        # Excel mangles Korean unless the file starts with a BOM
        assert up["content"].startswith(b"\xef\xbb\xbf")
        assert "이름,수량" in up["content"].decode("utf-8-sig")

    def test_non_csv_code_block_left_in_body_as_is(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        pub.post("C1", "100.0", "코드:\n```python\nprint(1)\n```", rich=False)
        assert not [k for k in client.calls if k[0] == "files_upload_v2"]

    def test_csv_upload_failure_reposts_as_body(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        client.queue_upload(RuntimeError("upload down"))
        client.queue_post({"ts": "222.000000"})
        audit: list = []
        pub = make_publisher(
            client, settings, markdown, splitter, verifier, block_builder, audit=audit
        )
        pub.post("C1", "100.0", "집계:\n```csv\n이름,수량\n김,3\n```", rich=False)
        assert any(a.get("kind") == "csv_upload_failed" for a in audit)
        reposts = [k for k in client.calls if k[0] == "chat_postMessage"]
        assert any("이름,수량" in (c[1].get("text") or "") for c in reposts)

    def test_a_rich_channel_hands_over_with_a_markdown_block(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        pub.post("C1", "100.0", "본문입니다", rich=True)
        _, kwargs = client.calls[0]
        assert kwargs["blocks"][0] == {"type": "markdown", "text": "본문입니다"}

    def test_when_the_rich_notation_is_rejected_it_is_downgraded_to_plain_text_and_resent(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post(SlackApiError("invalid_blocks"))
        client.queue_post({"ts": "222.000000"})
        audit: list = []
        pub = make_publisher(
            client, settings, markdown, splitter, verifier, block_builder, audit=audit
        )
        parent_ts = pub.post("C1", "100.0", "본문입니다", rich=True)
        assert parent_ts == "100.0"
        assert len(client.calls) == 2
        second_kwargs = client.calls[1][1]
        assert "blocks" not in second_kwargs
        assert second_kwargs["text"] == "본문입니다"
        assert any(a.get("kind") == "blocks_rejected" for a in audit)

    def test_resends_as_rich_in_smaller_pieces_if_block_count_limit(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        """A block-count overflow is a length problem, and downgrading to plain text drops tables and headings."""
        client = FakeWebClient()
        client.queue_post(SlackApiError("invalid_blocks", BLOCK_LIMIT_ERRORS))
        for i in range(20):
            client.queue_post({"ts": f"{200 + i}.000000"})
        audit: list = []
        pub = make_publisher(
            client, settings, markdown, splitter, verifier, block_builder, audit=audit
        )
        body = "\n\n".join(f"## 제목{i}\n\n문단{i}" for i in range(40))
        pub.post("C1", "100.0", body, rich=True)
        resend = client.calls[1:]
        assert len(resend) >= 2
        assert all("blocks" in kwargs for _, kwargs in resend)
        sent_body = "".join(kwargs["blocks"][0]["text"] for _, kwargs in resend)
        assert "제목0" in sent_body and "제목39" in sent_body
        assert any(a.get("kind") == "blocks_resplit" for a in audit)

    def test_if_it_cannot_be_split_further_it_falls_back_to_plain_text(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        """A single-line body cannot be split further, so retrying rich would loop on the same rejection."""
        client = FakeWebClient()
        client.queue_post(SlackApiError("invalid_blocks", BLOCK_LIMIT_ERRORS))
        client.queue_post({"ts": "222.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        pub.post("C1", "100.0", "한 줄뿐인 본문", rich=True)
        assert "blocks" not in client.calls[-1][1]

    def test_split_check_failure_is_recorded_with_offending_line(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        """A reason name alone leaves no trace of the markdown, so the offending line is recorded instead."""
        client = FakeWebClient()
        for i in range(5):
            client.queue_post({"ts": f"{100 + i}.000000"})
        audit: list = []
        pub = make_publisher(
            client, settings, markdown, splitter, verifier, block_builder, audit=audit
        )
        # The real splitter re-attaches table headers and fences, so only the splitter is faked here
        pub._splitter = fence_splitting_splitter(settings, block_builder)
        pub.post("C1", "100.0", "설명\n```python\nprint(1)\n```", rich=True)
        (record,) = [a for a in audit if a.get("kind") == "split_broken"]
        assert record["problems"] == ["0번 조각 코드블록 펜스 짝 안 맞음"]
        (grounds,) = record["evidence"]
        assert grounds["line_no"] == 2
        assert "```python" in grounds["excerpt"]

    def test_a_failure_during_fragment_sending_adds_partial_delivery_guidance_and_raises(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        long_text = "\n".join(f"줄{i}" for i in range(2000))
        client.queue_post({"ts": "1.000000"})
        client.queue_post(SlackApiError("some_other_error"))
        client.queue_post({"ts": "2.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        with pytest.raises(SlackError):
            pub.post("C1", "100.0", long_text, rich=False)
        notice_kwargs = client.calls[-1][1]
        assert "까지만 전달됐습니다" in notice_kwargs["text"]

    def test_a_failure_after_fragments_were_posted_is_distinguished_as_a_partial_post_exception(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        long_text = "\n".join(f"줄{i}" for i in range(2000))
        client.queue_post({"ts": "1.000000"})
        client.queue_post(SlackApiError("some_other_error"))
        client.queue_post({"ts": "2.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        with pytest.raises(PartialPostError) as exception_raised:
            pub.post("C1", "100.0", long_text, rich=False)
        assert exception_raised.value.sent == 1

    def test_failing_from_the_first_fragment_is_not_a_partial_post(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post(SlackApiError("some_other_error"))
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        with pytest.raises(SlackError) as exception_raised:
            pub.post("C1", "100.0", "짧은 답", rich=False)
        assert not isinstance(exception_raised.value, PartialPostError)

    def test_execution_model_notation_is_attached_only_in_rich_channel(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        assert pub.apply_elapsed_model_line("답변", "claude-opus-5", rich=False) == "답변"
        out = pub.apply_elapsed_model_line("답변", "claude-opus-5", rich=True)
        assert out == "답변\n> 주 실행모델 : claude-opus-5"

    def test_execution_model_notation_erases_existing_line_and_reattaches(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        before = "답변\n> 주 실행모델 : old-model"
        out = pub.apply_elapsed_model_line(before, "new-model", rich=True)
        assert out == "답변\n> 주 실행모델 : new-model"




class TestEmojiFailureTrace:
    """Swallowing every failure makes "the call failed" and "the call never happened" indistinguishable."""

    def _marker(self, failing: str):
        class failing_client:
            def reactions_add(self, **kwargs):
                if failing == "add":
                    raise RuntimeError("no_reaction")

            def reactions_remove(self, **kwargs):
                if failing == "remove":
                    raise RuntimeError("no_reaction")

        return ReactionMarker(failing_client())

    @pytest.mark.parametrize("behavior", ["add", "remove"])
    def test_failure_reason_is_recorded(self, behavior: str, caplog) -> None:
        marker = self._marker(behavior)
        with caplog.at_level(logging.DEBUG, logger="slack_cli_agent.slack.reactions"):
            getattr(marker, behavior)("C1", "100.0", "mag")
        assert any("no_reaction" in r.getMessage() for r in caplog.records)

    def test_success_leaves_nothing_at_all(self, caplog) -> None:
        marker = self._marker("add")
        with caplog.at_level(logging.DEBUG, logger="slack_cli_agent.slack.reactions"):
            marker.remove("C1", "100.0", "mag")
        assert caplog.records == []


class TestEmptyBodyPost:
    """An empty body makes split_for_blocks return nothing, so a silent skip would look like success."""

    def test_an_empty_body_in_a_rich_channel_leaves_a_warning_and_is_not_sent(
        self, settings, markdown, splitter, verifier, block_builder, caplog
    ) -> None:
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        with caplog.at_level(logging.WARNING):
            assert pub.post("C1", "100.0", "", rich=True) is None
        assert client.calls == []
        assert any("빈 본문" in r.getMessage() for r in caplog.records)

    def test_if_there_is_content_to_send_no_warning_is_left(
        self, settings, markdown, splitter, verifier, block_builder, caplog
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        with caplog.at_level(logging.WARNING):
            pub.post("C1", "100.0", "본문", rich=True)
        assert caplog.records == []


class TestMessageUpdate:
    """Update touches a single ts, so a correction that does not fit is rejected instead of truncated."""

    def test_a_rich_channel_updates_with_a_markdown_block(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        category = pub.update("C1", "100.0", "## 제목\n\n본문", rich=True)
        assert category == ["markdown"]
        kind, kwargs = client.calls[0]
        assert kind == "chat_update"
        assert kwargs["ts"] == "100.0"
        assert kwargs["blocks"][0]["text"] == "## 제목\n\n본문"

    def test_a_closing_quote_line_is_moved_down_into_a_context_block(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        """Update must use the same render as post, or a correction changes how the message looks."""
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        category = pub.update("C1", "100.0", "본문\n> 주 실행모델 : m", rich=True)
        assert category == ["markdown", "context"]

    def test_plain_channel_is_downgraded_to_mrkdwn(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        assert pub.update("C1", "100.0", "**굵게**", rich=False) == []
        _, kwargs = client.calls[0]
        assert kwargs["text"] == "*굵게*"
        assert "blocks" not in kwargs

    def test_does_not_update_when_it_does_not_fit_in_one_message(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        long_body = "\n\n".join(["가" * 3000] * 6)
        with pytest.raises(SlackError) as error:
            pub.update("C1", "100.0", long_body, rich=True)
        assert "조각" in str(error.value)
        assert client.calls == []

    def test_does_not_update_empty_corrected_copy(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        with pytest.raises(SlackError):
            pub.update("C1", "100.0", "   ", rich=True)
        assert client.calls == []

    def test_block_rejection_degrades_to_plain_text_and_updates_again(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        """Losing the whole correction is worse than landing it without formatting."""
        client = FakeWebClient()
        client.queue_update(SlackApiError("invalid_blocks"))
        record: list = []
        pub = make_publisher(
            client, settings, markdown, splitter, verifier, block_builder, audit=record
        )
        assert pub.update("C1", "100.0", "**굵게**", rich=True) == []
        kinds = [kind for kind, _ in client.calls]
        assert kinds == ["chat_update", "chat_update"]
        _, retry = client.calls[1]
        assert "blocks" not in retry
        assert retry["text"] == "*굵게*"
        assert [a["kind"] for a in record] == ["blocks_rejected"]

    def test_plain_text_update_failure_also_records_audit_and_exception_raised(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_update(SlackApiError("invalid_blocks"))
        client.queue_update(RuntimeError("cant_update_message"))
        record: list = []
        pub = make_publisher(
            client, settings, markdown, splitter, verifier, block_builder, audit=record
        )
        with pytest.raises(SlackError):
            pub.update("C1", "100.0", "본문", rich=True)
        assert [a["kind"] for a in record] == ["blocks_rejected", "post_failed"]
        assert record[-1]["error"] == "cant_update_message"

    def test_update_failure_is_left_in_audit(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        """A silently dropped update makes the review report claim a fix that never landed."""
        client = FakeWebClient()
        client.queue_update(RuntimeError("cant_update_message"))
        record: list = []
        pub = make_publisher(
            client, settings, markdown, splitter, verifier, block_builder, audit=record
        )
        with pytest.raises(SlackError):
            pub.update("C1", "100.0", "본문", rich=True)
        assert record and record[0]["error"] == "cant_update_message"


class TestSlackGateway:
    def test_the_event_is_distributed_to_every_registered_handler(self) -> None:
        gateway = SlackGateway(client=FakeWebClient())
        received: list[tuple[str, Mapping[str, Any]]] = []
        gateway.on("app_mention", lambda e: received.append(("a", e)))
        gateway.on("app_mention", lambda e: received.append(("b", e)))
        event = {"channel": "C1"}
        gateway.dispatch("app_mention", event)
        assert received == [("a", event), ("b", event)]

    def test_an_unregistered_event_type_does_nothing(self) -> None:
        """A handler of another type is the observation point; absence of side effects alone proves nothing."""
        gateway = SlackGateway(client=FakeWebClient())
        received_item: list[Mapping[str, Any]] = []
        gateway.on("app_mention", received_item.append)
        gateway.dispatch("reaction_added", {"reaction": "dango"})
        assert received_item == []

    def test_counts_handlers(self) -> None:
        gateway = SlackGateway(client=FakeWebClient())
        assert gateway.handler_count("message") == 0
        gateway.on("message", lambda e: None)
        assert gateway.handler_count("message") == 1


class TestSlackGatewayConnection:
    def test_events_api_payload_dispatched_by_event_type(self) -> None:
        gateway = SlackGateway(client=FakeWebClient())
        received: list[Mapping[str, Any]] = []
        gateway.on("app_mention", received.append)
        gateway.handle_events_api({"event": {"type": "app_mention", "channel": "C1"}})
        assert received == [{"type": "app_mention", "channel": "C1"}]

    def test_payload_without_event_does_nothing(self) -> None:
        """The handler on the empty type catches an implementation that dispatches an empty event."""
        gateway = SlackGateway(client=FakeWebClient())
        received_item: list[Mapping[str, Any]] = []
        gateway.on("app_mention", received_item.append)
        gateway.on("", received_item.append)
        gateway.handle_events_api({})
        gateway.handle_events_api({"event": {}})
        assert received_item == []

    def test_handler_exception_is_recorded_without_going_out(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One failing event must not drop the socket, which would lose every later request."""

        def boom(event: Mapping[str, Any]) -> None:
            raise RuntimeError("핸들러 실패")

        gateway = SlackGateway(client=FakeWebClient())
        gateway.on("message", boom)
        with caplog.at_level(logging.ERROR):
            gateway.handle_events_api({"event": {"type": "message"}})
        assert caplog.records

    def test_app_mention_is_logged_at_info(self, caplog: pytest.LogCaptureFixture) -> None:
        gateway = SlackGateway(client=FakeWebClient())
        with caplog.at_level(logging.INFO):
            gateway.handle_events_api(
                {"event": {"type": "app_mention", "channel": "C1", "ts": "1.0", "bot_id": "B1"}}
            )
        record = [r for r in caplog.records if r.levelno == logging.INFO and "이벤트 수신" in r.getMessage()]
        assert len(record) == 1
        assert "C1" in record[0].getMessage() and "1.0" in record[0].getMessage()

    def test_owner_message_logs_only_payload_structure_at_info_without_body(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        gateway = SlackGateway(client=FakeWebClient(), owner_user_id="U0EXAMPLE1")
        event = {
            "type": "message", "channel": "C1", "ts": "3.0", "user": "U0EXAMPLE1",
            "text": "비밀 본문", "client_msg_id": "abc-1", "team": "T1",
            "blocks": [{"type": "rich_text"}],
        }
        with caplog.at_level(logging.INFO):
            gateway.handle_events_api({"event": event, "type": "events_api"})
        record = [r.getMessage() for r in caplog.records if "소유자 이벤트 구조" in r.getMessage()]
        assert len(record) == 1
        assert "client_msg_id=abc-1" in record[0] and "team=있음" in record[0]
        assert "user_profile=없음" in record[0] and "rich_text" in record[0]
        assert "비밀 본문" not in record[0]

    def test_another_users_message_leaves_no_structure_log(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        gateway = SlackGateway(client=FakeWebClient(), owner_user_id="U0EXAMPLE1")
        with caplog.at_level(logging.INFO):
            gateway.handle_events_api({"event": {"type": "message", "channel": "C1", "user": "U1"}})
        assert not [r for r in caplog.records if "소유자 이벤트 구조" in r.getMessage()]

    def test_bot_authored_message_logged_at_info_human_message_not_logged_at_info(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        gateway = SlackGateway(client=FakeWebClient())
        with caplog.at_level(logging.INFO):
            gateway.handle_events_api(
                {"event": {"type": "message", "channel": "C1", "ts": "2.0", "user": "U1"}}
            )
        assert not [r for r in caplog.records if "이벤트 수신" in r.getMessage()]
        with caplog.at_level(logging.INFO):
            gateway.handle_events_api(
                {"event": {"type": "message", "channel": "C1", "ts": "3.0", "bot_id": "B2"}}
            )
        assert len([r for r in caplog.records if "이벤트 수신" in r.getMessage()]) == 1

    def test_blank_token_does_not_connect(self) -> None:
        gateway = SlackGateway(client=FakeWebClient())
        with pytest.raises(ConfigError):
            gateway.start("")

    def test_the_injected_connector_is_called_with_the_gateway_and_token(self) -> None:
        seen: list[tuple[object, str]] = []
        gateway = SlackGateway(
            client=FakeWebClient(), connector=lambda gw, token: seen.append((gw, token))
        )
        gateway.start("xapp-1-token")
        assert seen == [(gateway, "xapp-1-token")]


class TestSlackGatewayConnectionSuccessLog:
    """Without a success line, a live connection and a dead one look the same in the log."""

    def test_on_connection_logs_workspace_bot_and_profile(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = FakeWebClient()
        client.auth_test_response = {"team": "테스트팀", "user": "봇계정"}
        gateway = SlackGateway(client=client, profile_name="example")
        with caplog.at_level(logging.INFO):
            gateway.log_connected()
        assert any(
            "테스트팀" in r.message and "봇계정" in r.message and "example" in r.message
            for r in caplog.records
        )

    def test_auth_test_failure_remains_unconfirmed_without_exception(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class BrokenClient:
            def auth_test(self) -> dict:
                raise RuntimeError("네트워크 장애")

        gateway = SlackGateway(client=BrokenClient(), profile_name="example")
        with caplog.at_level(logging.INFO):
            gateway.log_connected()
        assert any("확인 안 됨" in r.message for r in caplog.records)

    def test_reconnection_log_has_different_phrase_from_first_connection(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = FakeWebClient()
        client.auth_test_response = {"team": "테스트팀", "user": "봇계정"}
        gateway = SlackGateway(client=client)
        with caplog.at_level(logging.INFO):
            gateway.log_connected()
            gateway.log_connected(reconnect=True)
        messages = [r.message for r in caplog.records]
        assert not any("재연결" in m for m in messages[:1])
        assert any("재연결" in m for m in messages[1:])

    def test_token_is_not_left_in_log(self, caplog: pytest.LogCaptureFixture) -> None:
        client = FakeWebClient()
        client.auth_test_response = {"team": "테스트팀", "user": "봇계정"}
        gateway = SlackGateway(client=client)
        with caplog.at_level(logging.INFO):
            gateway.log_connected()
        assert not any("xoxb-" in r.message or "xapp-" in r.message for r in caplog.records)


class TestConnectionStateTransitionDetection:
    """Logging every poll of is_connected() would hide the moment the socket actually connects."""

    def test_initial_connection_emits_initial(self) -> None:
        from slack_cli_agent.slack.gateway import ConnectionEdgeDetector

        detector = ConnectionEdgeDetector()
        assert detector.on_poll(True) == "initial"

    def test_does_not_emit_again_when_repeatedly_checked_while_connected(self) -> None:
        from slack_cli_agent.slack.gateway import ConnectionEdgeDetector

        detector = ConnectionEdgeDetector()
        assert detector.on_poll(True) == "initial"
        assert detector.on_poll(True) is None
        assert detector.on_poll(True) is None

    def test_emits_reconnect_when_it_attaches_again_after_a_drop(self) -> None:
        from slack_cli_agent.slack.gateway import ConnectionEdgeDetector

        detector = ConnectionEdgeDetector()
        assert detector.on_poll(True) == "initial"
        assert detector.on_poll(False) is None
        assert detector.on_poll(False) is None
        assert detector.on_poll(True) == "reconnect"

    def test_nothing_is_emitted_before_connection(self) -> None:
        from slack_cli_agent.slack.gateway import ConnectionEdgeDetector

        detector = ConnectionEdgeDetector()
        assert detector.on_poll(False) is None




@pytest.fixture
def gate() -> ResponseGate:
    return ResponseGate()


class TestEventListener:
    def test_app_mention_always_builds_context(self, gate: ResponseGate) -> None:
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "1.0", "text": "<@U_BOT> 안녕"}
        ctx = listener.from_app_mention(event)
        assert isinstance(ctx, RequestContext)
        assert ctx.unaddressed is False
        assert ctx.thread_ts == "1.0"

    def test_unfurl_attachment_is_loaded_into_context(self, gate: ResponseGate) -> None:
        """Slack unfurls a pasted link into event['attachments'], the only body for an unreadable channel."""
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        att = [{"from_url": "https://x.slack.com/archives/C9/p1", "text": "저쪽 본문"}]
        event = {"channel": "C1", "user": "U1", "ts": "1.0", "text": "<@U_BOT> 봐", "attachments": att}
        assert required_context(listener.from_app_mention(event)).unfurl_attachments == tuple(att)
        msg = {"channel": "C1", "user": "U1", "ts": "2.0", "text": "<@U_BOT> 봐",
               "attachments": att, "channel_type": "im"}
        assert required_context(listener.from_message(msg)).unfurl_attachments == tuple(att)

    def test_no_attachment_gives_empty_tuple(self, gate: ResponseGate) -> None:
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "1.0", "text": "<@U_BOT> 안녕"}
        assert required_context(listener.from_app_mention(event)).unfurl_attachments == ()

    def test_mention_with_only_bot_id_and_no_user_finds_the_user_by_bots_info(
        self, gate: ResponseGate
    ) -> None:
        """A bot message posted with chat:write.customize has no user field, so a known bot looks unknown."""

        class BotsInfoClient(FakeWebClient):
            def bots_info(self, **kwargs: Any) -> dict:
                self.calls.append(("bots_info", kwargs))
                return {"bot": {"user_id": "U_CTRL"}}

        client = BotsInfoClient()
        listener = EventListener(client, ChannelRegistry(Path("/nonexistent.json")), gate,
                                 identity=fake_identity())
        event = {"channel": "C1", "bot_id": "B_CTRL", "ts": "1.0", "text": "<@U_BOT> 봐줘"}
        assert required_context(listener.from_app_mention(event)).user == "U_CTRL"
        assert required_context(listener.from_app_mention(event)).user == "U_CTRL"
        assert [name for name, _ in client.calls] == ["bots_info"]

    def test_user_empty_when_bots_info_fails(self, gate: ResponseGate) -> None:
        class FailingClient(FakeWebClient):
            def bots_info(self, **kwargs: Any) -> dict:
                raise RuntimeError("ratelimited")

        listener = EventListener(FailingClient(), ChannelRegistry(Path("/nonexistent.json")), gate,
                                 identity=fake_identity())
        event = {"channel": "C1", "bot_id": "B_CTRL", "ts": "1.0", "text": "<@U_BOT> 봐줘"}
        assert required_context(listener.from_app_mention(event)).user == ""

    def test_bots_info_transient_failure_asks_once_more_on_the_spot_and_recovers(
        self, gate: ResponseGate
    ) -> None:
        """An empty user drops the leading mention, so the calling bot never sees the reply."""

        class FlakyClient(FakeWebClient):
            def bots_info(self, **kwargs: Any) -> dict:
                self.calls.append(("bots_info", kwargs))
                if len(self.calls) == 1:
                    raise RuntimeError("connection reset")
                return {"bot": {"user_id": "U_CTRL"}}

        client = FlakyClient()
        listener = EventListener(client, ChannelRegistry(Path("/nonexistent.json")), gate,
                                 identity=fake_identity())
        event = {"channel": "C1", "bot_id": "B_CTRL", "ts": "1.0", "text": "<@U_BOT> 봐줘"}
        assert required_context(listener.from_app_mention(event)).user == "U_CTRL"
        assert required_context(listener.from_app_mention(event)).user == "U_CTRL"
        assert [name for name, _ in client.calls] == ["bots_info", "bots_info"]

    def test_bots_info_consecutive_failures_ask_again_with_interval_and_success_cached(
        self, gate: ResponseGate
    ) -> None:
        """Failures are not cached, but the lookup must not repeat on every event either."""
        now = [1000.0]

        class OutageClient(FakeWebClient):
            down = True

            def bots_info(self, **kwargs: Any) -> dict:
                self.calls.append(("bots_info", kwargs))
                if self.down:
                    raise RuntimeError("ratelimited")
                return {"bot": {"user_id": "U_CTRL"}}

        client = OutageClient()
        listener = EventListener(client, ChannelRegistry(Path("/nonexistent.json")), gate,
                                 identity=fake_identity(), clock=lambda: now[0],
                                 bot_user_retry_interval_sec=60.0)
        event = {"channel": "C1", "bot_id": "B_CTRL", "ts": "1.0", "text": "<@U_BOT> 봐줘"}
        assert required_context(listener.from_app_mention(event)).user == ""
        assert len(client.calls) == 2
        now[0] += 30
        assert required_context(listener.from_app_mention(event)).user == ""
        assert len(client.calls) == 2
        client.down = False
        now[0] += 31
        assert required_context(listener.from_app_mention(event)).user == "U_CTRL"
        assert len(client.calls) == 3
        assert required_context(listener.from_app_mention(event)).user == "U_CTRL"
        assert len(client.calls) == 3

    def test_bots_info_failure_left_as_warning_log(
        self, gate: ResponseGate, caplog: pytest.LogCaptureFixture
    ) -> None:
        class FailingClient(FakeWebClient):
            def bots_info(self, **kwargs: Any) -> dict:
                raise RuntimeError("ratelimited")

        listener = EventListener(FailingClient(), ChannelRegistry(Path("/nonexistent.json")), gate,
                                 identity=fake_identity())
        event = {"channel": "C1", "bot_id": "B_CTRL", "ts": "1.0", "text": "<@U_BOT> 봐줘"}
        with caplog.at_level(logging.WARNING):
            listener.from_app_mention(event)
        assert any("B_CTRL" in r.getMessage() for r in caplog.records)

    def test_dm_message_becomes_context_immediately(self, gate: ResponseGate) -> None:
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "D1", "user": "U1", "ts": "1.0", "text": "안녕",
                 "channel_type": "im"}
        ctx = listener.from_message(event)
        assert ctx is not None
        assert ctx.is_direct_message is True

    def test_filters_bot_own_messages(self, gate: ResponseGate) -> None:
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "D1", "user": "U_BOT", "ts": "1.0", "text": "안녕",
                 "channel_type": "im", "bot_id": "B1"}
        assert listener.from_message(event) is None

    def test_a_channel_message_with_a_mention_is_filtered_because_app_mention_already_receives_it(
        self, gate: ResponseGate
    ) -> None:
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0",
                 "text": "<@U_BOT> 다시 봐줘"}
        assert listener.from_message(event) is None

    def test_a_thread_reply_in_an_unregistered_channel_is_accepted_only_if_the_name_is_called(
        self, gate: ResponseGate
    ) -> None:
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0",
                 "text": "고마워"}
        assert listener.from_message(event) is None

    def test_answer_top_level_channel_accepts_top_post_without_mention(
        self, gate: ResponseGate, tmp_path: Path
    ) -> None:
        channels_file = tmp_path / "channels.json"
        channels_file.write_text('{"C1": {"answer_top_level": true}}', encoding="utf-8")
        registry = ChannelRegistry(channels_file)
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "text": "오늘 배포 어떻게 됐어"}
        ctx = listener.from_message(event)
        assert ctx is not None
        assert ctx.unaddressed is True

    def test_answer_top_level_off_channel_top_post_filtered(
        self, gate: ResponseGate, tmp_path: Path
    ) -> None:
        channels_file = tmp_path / "channels.json"
        channels_file.write_text('{"C1": {"answer_top_level": false}}', encoding="utf-8")
        registry = ChannelRegistry(channels_file)
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "text": "오늘 배포 어떻게 됐어"}
        assert listener.from_message(event) is None

    def test_answer_top_level_channel_self_mention_top_post_left_to_app_mention(
        self, gate: ResponseGate, tmp_path: Path
    ) -> None:
        channels_file = tmp_path / "channels.json"
        channels_file.write_text('{"C1": {"answer_top_level": true}}', encoding="utf-8")
        registry = ChannelRegistry(channels_file)
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "text": "<@U_BOT> 봐줘"}
        assert listener.from_message(event) is None

    def test_answer_top_level_channel_top_post_calling_other_bot_left_to_that_bot(
        self, gate: ResponseGate, tmp_path: Path
    ) -> None:
        channels_file = tmp_path / "channels.json"
        channels_file.write_text('{"C1": {"answer_top_level": true}}', encoding="utf-8")
        registry = ChannelRegistry(channels_file)
        listener = EventListener(
            FakeWebClient(), registry, gate, identity=fake_identity(),
            is_bot=lambda uid: uid == "UOTHERBOT",
        )
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "text": "<@UOTHERBOT> 봐줘"}
        assert listener.from_message(event) is None

    def test_answer_unaddressed_on_channel_accepts_reply_to_followup_question_in_bot_thread(
        self, gate: ResponseGate, tmp_path: Path
    ) -> None:
        channels_file = tmp_path / "channels.json"
        channels_file.write_text(
            '{"C1": {"answer_unaddressed": true}}', encoding="utf-8"
        )
        registry = ChannelRegistry(channels_file)
        client = FakeWebClient()
        client.set_replies_response({
            "messages": [{"user": "U_BOT", "text": "지금 반영할까요?"}]
        })
        listener = EventListener(client, registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0",
                 "text": "네"}
        ctx = listener.from_message(event)
        assert ctx is not None
        assert ctx.unaddressed is True

    def test_thread_reply_also_sent_to_channel_is_accepted_if_a_bot_is_in_the_thread(
        self, gate: ResponseGate, tmp_path: Path
    ) -> None:
        """Slack tags a reply sent to the channel as well with subtype thread_broadcast."""
        channels_file = tmp_path / "channels.json"
        channels_file.write_text(
            '{"C1": {"answer_unaddressed": true}}', encoding="utf-8"
        )
        registry = ChannelRegistry(channels_file)
        client = FakeWebClient()
        client.set_replies_response({
            "messages": [{"user": "U_BOT", "text": "지금 반영할까요?"}]
        })
        listener = EventListener(client, registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0",
                 "subtype": "thread_broadcast", "text": "네"}
        ctx = listener.from_message(event)
        assert ctx is not None
        assert ctx.thread_ts == "1.0"
        assert ctx.unaddressed is True

    def test_a_short_approval_after_asking_with_only_a_marker_is_also_accepted_as_a_persistent_flag(
        self, gate: ResponseGate, tmp_path: Path
    ) -> None:
        """An [[ASK]]-only question leaves no question wording, so the stored awaiting flag must decide."""

        class FakeAwaiting:
            def set_awaiting(self, channel: str, thread_ts: str, waiting: bool) -> None:
                pass

            def is_awaiting(self, channel: str, thread_ts: str) -> bool:
                return (channel, thread_ts) == ("C1", "1.0")

        channels_file = tmp_path / "channels.json"
        channels_file.write_text('{"C1": {"answer_unaddressed": true}}', encoding="utf-8")
        registry = ChannelRegistry(channels_file)
        client = FakeWebClient()
        client.set_replies_response({
            "messages": [{"user": "U_BOT", "text": "확인했습니다."}]
        })
        listener = EventListener(
            client, registry, gate, identity=fake_identity(), awaiting=FakeAwaiting()
        )
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0",
                 "text": "좋아"}
        ctx = listener.from_message(event)
        assert ctx is not None
        assert ctx.unaddressed is True

    def test_without_persistence_flag_short_answer_lacking_question_vocabulary_is_filtered(
        self, gate: ResponseGate, tmp_path: Path
    ) -> None:
        """Without an awaiting port, only the live asked_back check applies."""
        channels_file = tmp_path / "channels.json"
        channels_file.write_text('{"C1": {"answer_unaddressed": true}}', encoding="utf-8")
        registry = ChannelRegistry(channels_file)
        client = FakeWebClient()
        client.set_replies_response({
            "messages": [{"user": "U_BOT", "text": "확인했습니다."}]
        })
        listener = EventListener(client, registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0",
                 "text": "좋아"}
        assert listener.from_message(event) is None

    def test_skips_thread_without_bot(self, gate: ResponseGate, tmp_path: Path) -> None:
        channels_file = tmp_path / "channels.json"
        channels_file.write_text(
            '{"C1": {"answer_unaddressed": true}}', encoding="utf-8"
        )
        registry = ChannelRegistry(channels_file)
        client = FakeWebClient()
        client.set_replies_response({"messages": [{"user": "U1", "text": "아무 말"}]})
        listener = EventListener(client, registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0",
                 "text": "고마워"}
        assert listener.from_message(event) is None

    def test_a_thread_only_other_bots_spoke_in_is_not_one_this_bot_joined(
        self, gate: ResponseGate, tmp_path: Path
    ) -> None:
        """Treating any bot_id as this bot would join threads another bot answered."""
        channels_file = tmp_path / "channels.json"
        channels_file.write_text('{"C1": {"answer_unaddressed": true}}', encoding="utf-8")
        registry = ChannelRegistry(channels_file)
        client = FakeWebClient()
        client.set_replies_response({
            "messages": [{"bot_id": "B_OTHER", "text": "지금 반영할까요?"}]
        })
        listener = EventListener(client, registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0",
                 "text": "네"}
        assert listener.from_message(event) is None

    def test_thread_spoken_under_this_bots_bot_id_is_one_it_joined(
        self, gate: ResponseGate, tmp_path: Path
    ) -> None:
        """A message posted by a bot carries bot_id instead of user."""
        channels_file = tmp_path / "channels.json"
        channels_file.write_text('{"C1": {"answer_unaddressed": true}}', encoding="utf-8")
        registry = ChannelRegistry(channels_file)
        client = FakeWebClient()
        client.set_replies_response({
            "messages": [{"bot_id": "B_BOT", "text": "지금 반영할까요?"}]
        })
        listener = EventListener(client, registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0",
                 "text": "네"}
        ctx = listener.from_message(event)
        assert ctx is not None
        assert ctx.unaddressed is True

    def test_a_reaction_is_accepted_only_for_the_target_emoji_and_the_bots_own_reply(
        self, gate: ResponseGate
    ) -> None:
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        allowed = frozenset({POSTMORTEM_EMOJI, FORMAT_REVIEW_EMOJI})
        good = {"reaction": POSTMORTEM_EMOJI, "item": {"type": "message", "channel": "C1", "ts": "1.0"},
                "item_user": "U_BOT", "user": "U1"}
        assert listener.from_reaction(good, allowed) == (POSTMORTEM_EMOJI, "C1", "1.0", "U1")

        not_bot_msg = {**good, "item_user": "U1"}
        assert listener.from_reaction(not_bot_msg, allowed) is None

        wrong_emoji = {**good, "reaction": "thumbsup"}
        assert listener.from_reaction(wrong_emoji, allowed) is None

        self_reaction = {**good, "user": "U_BOT"}
        assert listener.from_reaction(self_reaction, allowed) is None

    def test_without_item_user_it_is_not_received(self, gate: ResponseGate) -> None:
        """A real reaction_added always carries item_user; accepting events without it fires on any message."""
        registry = ChannelRegistry(Path("/nonexistent.json"))
        client = FakeWebClient()
        listener = EventListener(client, registry, gate, identity=fake_identity())
        event = {"reaction": POSTMORTEM_EMOJI,
                 "item": {"type": "message", "channel": "C1", "ts": "1.0"},
                 "user": "U1"}
        assert listener.from_reaction(event, frozenset({POSTMORTEM_EMOJI})) is None
        assert client.calls == []

    def test_does_not_take_reactions_when_identity_unknown(self, gate: ResponseGate) -> None:
        """Without a known identity the item_user check cannot run, so review would fire on others' messages."""
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(
            FakeWebClient(), registry, gate, identity=fake_identity(user_id="", bot_id="")
        )
        event = {"reaction": POSTMORTEM_EMOJI,
                 "item": {"type": "message", "channel": "C1", "ts": "1.0"},
                 "item_user": "U1", "user": "U2"}
        assert listener.from_reaction(event, frozenset({POSTMORTEM_EMOJI})) is None




@pytest.fixture
def notices() -> NoticeCatalog:
    return NoticeCatalog()


class TestTranscriptBuilder:
    def test_turns_thread_record_into_record_with_speaker_marks(
        self, settings: RuntimeSettings, notices: NoticeCatalog
    ) -> None:
        client = FakeWebClient()
        client.set_replies_response({
            "messages": [
                {"ts": "1700000000.000001", "user": "U1", "text": "안녕하세요"},
                {"ts": "1700000001.000001", "user": "U_BOT", "text": "네 안녕하세요"},
            ]
        })
        builder = TranscriptBuilder(
            client, settings, notices,
            name_resolver=lambda uid: {"U1": "김철수"}.get(uid, ""),
            identity=fake_identity(), bot_display_name="테스트봇",
        )
        body = builder.thread_transcript("C1", "1700000000.000001", before_ts=None)
        assert "김철수" in body
        assert "테스트봇" in body
        assert "안녕하세요" in body

    def test_speech_sent_with_file_attached_is_also_put_in_record(
        self, settings: RuntimeSettings, notices: NoticeCatalog
    ) -> None:
        """A message missing from the transcript is invisible to the model."""
        client = FakeWebClient()
        client.set_replies_response({
            "messages": [
                {"ts": "1700000000.000001", "user": "U1", "subtype": "file_share", "text": "이 그림 봐줘"},
            ]
        })
        builder = TranscriptBuilder(
            client, settings, notices,
            name_resolver=lambda uid: {"U1": "김철수"}.get(uid, ""),
            identity=fake_identity(), bot_display_name="테스트봇",
        )
        body = builder.thread_transcript("C1", "1700000000.000001", before_ts=None)
        assert "이 그림 봐줘" in body

    def test_channel_join_notification_is_not_put_in_the_record(
        self, settings: RuntimeSettings, notices: NoticeCatalog
    ) -> None:
        client = FakeWebClient()
        client.set_replies_response({
            "messages": [
                {"ts": "1700000000.000001", "user": "U1", "subtype": "channel_join", "text": "들어왔습니다"},
            ]
        })
        builder = TranscriptBuilder(
            client, settings, notices,
            name_resolver=lambda uid: {"U1": "김철수"}.get(uid, ""),
            identity=fake_identity(), bot_display_name="테스트봇",
        )
        assert "들어왔습니다" not in builder.thread_transcript("C1", "1700000000.000001", before_ts=None)

    def test_another_bots_words_are_not_written_under_this_bots_name(
        self, settings: RuntimeSettings, notices: NoticeCatalog
    ) -> None:
        """Catch-up reuses this speaker check, so a wrong label is not the only consequence."""
        client = FakeWebClient()
        client.set_replies_response({
            "messages": [
                {"ts": "1700000000.000001", "bot_id": "B_OTHER",
                 "bot_profile": {"name": "잠만보"}, "text": "다른 봇의 답"},
            ]
        })
        builder = TranscriptBuilder(
            client, settings, notices, name_resolver=lambda uid: "",
            identity=fake_identity(), bot_display_name="테스트봇",
        )
        body = builder.thread_transcript("C1", "1700000000.000001", before_ts=None)
        assert "다른 봇의 답" in body
        assert "테스트봇" not in body
        assert "잠만보" in body

    def test_notice_text_is_excluded_from_record(
        self, settings: RuntimeSettings, notices: NoticeCatalog
    ) -> None:
        client = FakeWebClient()
        client.set_replies_response({
            "messages": [
                {"ts": "1700000000.000001", "user": "U1", "text": notices.render("ask_what")},
            ]
        })
        builder = TranscriptBuilder(
            client, settings, notices, name_resolver=lambda uid: "김철수",
            identity=fake_identity(),
        )
        body = builder.thread_transcript("C1", "1700000000.000001", before_ts=None)
        assert body == ""

    def _builder(
        self, settings: RuntimeSettings, notices: NoticeCatalog
    ) -> TranscriptBuilder:
        return TranscriptBuilder(
            FakeWebClient(), settings, notices, name_resolver=lambda uid: "김철수",
            identity=fake_identity(),
        )

    def test_with_history_attaches_the_speaker_head_even_without_past_conversation(
        self, settings: RuntimeSettings, notices: NoticeCatalog
    ) -> None:
        out = self._builder(settings, notices).with_history(
            "", CurrentMessage(ts="1700000000.000001", user="U1", raw_text="지금 말", body="지금 말")
        )
        assert out.startswith("[")
        assert "김철수" in out.splitlines()[0]
        assert out.endswith("지금 말")

    def test_with_history_prepends_past_conversation_and_nails_down_not_to_answer_again(
        self, settings: RuntimeSettings, notices: NoticeCatalog
    ) -> None:
        out = self._builder(settings, notices).with_history(
            "[10:00 김철수]\n안녕",
            CurrentMessage(ts="1700000000.000001", user="U1", raw_text="지금 말", body="지금 말"),
        )
        assert "지난 대화" in out
        assert "안녕" in out
        assert out.endswith("지금 말")
        assert out.splitlines()[-2].startswith("[")

    def test_with_history_tells_to_read_a_short_question_in_prior_topic_right_before_current_turn(
        self, settings: RuntimeSettings, notices: NoticeCatalog
    ) -> None:
        out = self._builder(settings, notices).with_history(
            "[10:00 김철수]\n옵션을 켜자",
            CurrentMessage(ts="1700000000.000001", user="U1", raw_text="켜져있니?", body="켜져있니?"),
        )
        hint_at = out.index("직전에 논의하던 주제")
        assert out.index("===== 여기까지가 지난 대화다 =====") < hint_at < out.rindex("[")
        assert "맥락을 잡는 데만 쓴다" not in out
        assert "지난 말에는 다시 답하지 않고 지금 질문에만 답한다" in out

    def test_current_utterance_head_has_the_same_form_as_a_transcript_line(
        self, settings: RuntimeSettings, notices: NoticeCatalog
    ) -> None:
        builder = self._builder(settings, notices)
        head = builder.tag_current(
            CurrentMessage(ts="1700000000.000001", user="U1", raw_text="<@U9> 봐라", body="<@U9> 봐라")
        ).splitlines()[0]
        assert re.match(r"^\[\d\d:\d\d:\d\d .+ -> .+\]$", head), head

    def test_with_history_rejects_a_string_without_a_head(
        self, settings: RuntimeSettings, notices: NoticeCatalog
    ) -> None:
        # A bare body used to pass straight through.
        with pytest.raises(TypeError):
            self._builder(settings, notices).with_history("", "지금 말")  # type: ignore[arg-type]




class TestAttachmentStore:
    def test_downloads_and_saves_the_attachment(self, tmp_path: Path) -> None:
        attach_dir = tmp_path / "attach"

        def downloader(url: str, token: str) -> DownloadResult:
            return DownloadResult(content_type="image/png", data=b"pngdata")

        store = AttachmentStore(
            attach_dir=attach_dir,
            token_provider=lambda: "xoxb-token",
            downloader=downloader,
        )
        event = {"ts": "1700000000.0", "files": [
            {"name": "photo.png", "url_private_download": "https://slack/x", "size": 10}
        ]}
        saved = store.save(event)
        assert len(saved) == 1
        assert Path(saved[0].path).read_bytes() == b"pngdata"
        assert saved[0].name == "photo.png"

    def test_no_token_is_skipped(self, tmp_path: Path) -> None:
        store = AttachmentStore(
            attach_dir=tmp_path / "attach",
            token_provider=lambda: "",
            downloader=lambda url, token: DownloadResult("image/png", b"x"),
        )
        saved = store.save({"ts": "1", "files": [{"name": "a.png", "url_private_download": "u"}]})
        assert saved == []

    def test_skips_when_permissionless_login_screen_returns(self, tmp_path: Path) -> None:
        """An unauthorized download returns 200 with an HTML login page."""
        def downloader(url: str, token: str) -> DownloadResult:
            return DownloadResult(content_type="text/html", data=b"<html>login</html>")

        store = AttachmentStore(
            attach_dir=tmp_path / "attach",
            token_provider=lambda: "xoxb-token",
            downloader=downloader,
        )
        saved = store.save({"ts": "1", "files": [{"name": "a.png", "url_private_download": "u", "size": 5}]})
        assert saved == []

    def test_skips_attachment_over_upper_bound(self, tmp_path: Path) -> None:
        store = AttachmentStore(
            attach_dir=tmp_path / "attach",
            token_provider=lambda: "xoxb-token",
            downloader=lambda url, token: DownloadResult("image/png", b"x"),
            max_bytes=100,
        )
        saved = store.save({"ts": "1", "files": [
            {"name": "a.png", "url_private_download": "u", "size": 1000}
        ]})
        assert saved == []

    def test_local_path_absolute_even_if_attach_dir_relative(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """A relative local_path resolves against the engine cwd, which is the workdir, not the save path."""
        monkeypatch.chdir(tmp_path)
        store = AttachmentStore(
            attach_dir=Path("relative-attach"),
            token_provider=lambda: "xoxb-token",
            downloader=lambda url, token: DownloadResult("image/png", b"x"),
        )
        saved = store.save({"ts": "1", "files": [
            {"name": "a.png", "url_private_download": "u", "size": 1}
        ]})
        assert len(saved) == 1
        assert Path(saved[0].path).is_absolute()

    def test_a_save_failure_skips_only_that_file(self, tmp_path: Path) -> None:
        """One attachment's write failure used to abort the whole channel, since catch-up has no try here."""
        attach_dir = tmp_path / "attach"
        # A file sits where the directory must go, so mkdir really fails
        attach_dir.parent.mkdir(parents=True, exist_ok=True)
        attach_dir.write_text("이미 파일이다", encoding="utf-8")

        store = AttachmentStore(
            attach_dir=attach_dir,
            token_provider=lambda: "xoxb-token",
            downloader=lambda url, token: DownloadResult("image/png", b"x"),
        )
        saved = store.save({"ts": "1", "files": [
            {"name": "a.png", "url_private_download": "u", "size": 1}
        ]})
        assert saved == []

    def test_cleanup_deletes_files_past_retention_period(self, tmp_path: Path) -> None:
        attach_dir = tmp_path / "attach"
        sub = attach_dir / "1700000000.0"
        sub.mkdir(parents=True)
        old_file = sub / "old.png"
        old_file.write_bytes(b"x")
        import os
        old_time = 0
        os.utime(old_file, (old_time, old_time))

        store = AttachmentStore(
            attach_dir=attach_dir,
            token_provider=lambda: "x",
            downloader=lambda url, token: DownloadResult("image/png", b"x"),
            keep_hours=1,
        )
        erased_count = store.cleanup(now=old_time + 3600 * 2)
        assert not old_file.exists()
        assert not sub.exists()
        assert erased_count == 1

    def test_cleanup_returns_deleted_count(self, tmp_path: Path) -> None:
        """Without a count, nothing deleted and never having run look the same in the log."""
        attach_dir = tmp_path / "attach"
        attach_dir.mkdir(parents=True)
        store = AttachmentStore(
            attach_dir=attach_dir,
            token_provider=lambda: "x",
            downloader=lambda url, token: DownloadResult("image/png", b"x"),
            keep_hours=1,
        )
        assert store.cleanup(now=1_700_000_000.0) == 0

    def test_cleanup_records_failure_without_swallowing(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Passing silently makes a permission failure look like a normal clean run."""
        import os

        attach_dir = tmp_path / "attach"
        sub = attach_dir / "1700000000.0"
        sub.mkdir(parents=True)
        old_file = sub / "old.png"
        old_file.write_bytes(b"x")
        os.utime(old_file, (0, 0))
        # unlink fails when the parent directory is not writable
        sub.chmod(0o500)
        store = AttachmentStore(
            attach_dir=attach_dir,
            token_provider=lambda: "x",
            downloader=lambda url, token: DownloadResult("image/png", b"x"),
            keep_hours=1,
        )
        try:
            with caplog.at_level(logging.WARNING):
                assert store.cleanup(now=3600 * 2) == 0
        finally:
            sub.chmod(0o700)
        assert [r for r in caplog.records if "첨부" in r.getMessage()]


class TestCompletionMarkerRemovesAllIncompleteMarkers:
    """Two processes add unfinished marks, so a final mark clearing only one leaves the other behind."""

    def _removed(self, method: str) -> set[str]:
        client = FakeWebClient()
        getattr(ReactionMarker(client), method)("C1", "1.0")
        return {name for _, _, name in client.reaction_remove_calls}

    def test_mark_done_also_removes_the_hourglass(self) -> None:
        assert "hourglass" in self._removed("mark_done")

    def test_mark_silent_also_removes_the_hourglass(self) -> None:
        assert "hourglass" in self._removed("mark_silent")

    def test_mark_watch_also_removes_the_hourglass(self) -> None:
        assert "hourglass" in self._removed("mark_watch")

    def test_previously_failed_request_clears_failure_marker_when_it_succeeds(self) -> None:
        """A leftover x after a successful retry reads as a failure."""
        assert "x" in self._removed("mark_done")

    def test_mark_failed_does_not_remove_the_marker_it_adds(self) -> None:
        """x is both an unfinished mark and the failure mark, so it is not removed and re-added."""
        assert self._removed("mark_failed") == {"eyes", "hourglass", WATCH_MARK_EMOJI}


class TestWatchMarkerIsAlsoCleanedUp:
    """The watch mark is an unfinished mark, so removal is centralized instead of left to each caller."""

    def test_done_marker_strips_watch_marker(self) -> None:
        client = FakeWebClient()
        ReactionMarker(client).mark_done("C1", "1.0")
        removed = {name for _, _, name in client.reaction_remove_calls}
        assert WATCH_MARK_EMOJI in removed

    def test_failure_marker_removes_watch_marker(self) -> None:
        client = FakeWebClient()
        ReactionMarker(client).mark_failed("C1", "1.0")
        removed = {name for _, _, name in client.reaction_remove_calls}
        assert WATCH_MARK_EMOJI in removed

    def test_when_adding_the_watch_marker_it_does_not_remove_itself(self) -> None:
        """Removing and re-adding the same mark would only spend one more Slack call."""
        client = FakeWebClient()
        ReactionMarker(client).mark_watch("C1", "1.0")
        removed = {name for _, _, name in client.reaction_remove_calls}
        assert WATCH_MARK_EMOJI not in removed
        assert client.reaction_add_calls == [("C1", "1.0", WATCH_MARK_EMOJI)]

    def test_the_unfinished_verdict_set_is_the_source_as_is(self) -> None:
        """Widening the recovery-scan set would re-run watch-delegated requests as recovery targets."""
        assert WATCH_MARK_EMOJI not in UNFINISHED_EMOJI
        assert UNFINISHED_EMOJI | {WATCH_MARK_EMOJI} == STALE_ON_SETTLE


class TestWatchMarkerRemovalFailureLeftInOpsLog:
    """Slack also raises no_reaction when the emoji was never there, which is not a removal failure."""

    class partially_failing_client:
        def __init__(self, failure_name: str, reason: str = "ratelimited") -> None:
            self.failure_name = failure_name
            self.reason = reason
            self.removed: list[str] = []
            self.added: list[str] = []

        def reactions_remove(self, *, channel: str, timestamp: str, name: str) -> None:
            if name == self.failure_name:
                raise RuntimeError(self.reason)
            self.removed.append(name)

        def reactions_add(self, *, channel: str, timestamp: str, name: str) -> None:
            self.added.append(name)

    def test_failure_removing_only_the_watch_marker_leaves_a_warning(self, caplog) -> None:
        client = self.partially_failing_client(WATCH_MARK_EMOJI)
        with caplog.at_level(logging.WARNING, logger="slack_cli_agent.slack.reactions"):
            ReactionMarker(client).mark_done("C1", "1.0")

        assert client.added == ["white_check_mark"]
        warning = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warning, "감시 표식이 남았는데 운영 로그에 아무 흔적이 없다"
        assert any(WATCH_MARK_EMOJI in r.getMessage() for r in warning)

    def test_error_from_absence_is_not_a_warning(self, caplog) -> None:
        """no_reaction means the emoji was never there, so the goal is already met."""
        client = self.partially_failing_client(WATCH_MARK_EMOJI, reason="no_reaction")
        with caplog.at_level(logging.WARNING, logger="slack_cli_agent.slack.reactions"):
            ReactionMarker(client).mark_done("C1", "1.0")

        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    def test_no_warning_if_all_are_erased(self, caplog) -> None:
        client = self.partially_failing_client("없는이름")
        with caplog.at_level(logging.WARNING, logger="slack_cli_agent.slack.reactions"):
            ReactionMarker(client).mark_failed("C1", "1.0")

        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    def test_remove_returns_whether_it_was_removed(self) -> None:
        """Callers cannot retry or warn unless removal reports failure."""
        client = self.partially_failing_client(WATCH_MARK_EMOJI)
        marker = ReactionMarker(client)
        assert marker.remove("C1", "1.0", "eyes") is True
        assert marker.remove("C1", "1.0", WATCH_MARK_EMOJI) is False

    def test_no_reaction_is_treated_as_removed(self) -> None:
        client = self.partially_failing_client(WATCH_MARK_EMOJI, reason="no_reaction")
        assert ReactionMarker(client).remove("C1", "1.0", WATCH_MARK_EMOJI) is True


class TestRetriesAfterSingleRemovalFailure:
    """reactions_remove fails transiently under load, and without a retry the stale mark stays forever."""

    class first_call_only_failing_client:
        def __init__(self, failure_name: str) -> None:
            self.failure_name = failure_name
            self.call_count: dict[str, int] = {}
            self.removed: list[str] = []
            self.added: list[str] = []

        def reactions_remove(self, *, channel: str, timestamp: str, name: str) -> None:
            self.call_count[name] = self.call_count.get(name, 0) + 1
            if name == self.failure_name and self.call_count[name] == 1:
                raise RuntimeError("ratelimited")
            self.removed.append(name)

        def reactions_add(self, *, channel: str, timestamp: str, name: str) -> None:
            self.added.append(name)

    def test_transient_failure_is_erased_by_retry_and_no_warning(self, caplog) -> None:
        client = self.first_call_only_failing_client("eyes")
        with caplog.at_level(logging.WARNING, logger="slack_cli_agent.slack.reactions"):
            ReactionMarker(client).mark_done("C1", "1.0")

        assert "eyes" in client.removed
        assert client.call_count["eyes"] == 2
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
        assert client.added == ["white_check_mark"]
