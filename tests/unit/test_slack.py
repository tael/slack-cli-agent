from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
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
    def test_slack_ts_는_소수_6자리로_고정한다(self, settings: RuntimeSettings) -> None:
        """A Slack ts carries 6 decimals, so a 7-digit input must be truncated."""
        client = FakeWebClient()
        reader = HistoryReader(client, settings)
        assert reader.slack_ts(1788253544.4080493) == "1788253544.408049"
        assert reader.slack_ts("1788253544.408049") == "1788253544.408049"

    def test_연속_호출_간격이_최소간격보다_짧으면_그만큼_잔다(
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

    def test_빈_응답이면_재시도하고_그중_한번이라도_차있으면_그것을_돌려준다(
        self, settings: RuntimeSettings
    ) -> None:
        client = FakeWebClient()
        client.queue_history({"ok": True, "messages": []})
        client.queue_history({"ok": True, "messages": [{"ts": "1", "text": "hi"}]})
        clock = FakeClock()
        reader = HistoryReader(client, settings, clock=clock.time, sleep=clock.sleep)
        msgs = reader.read_history("C1", "0.000000", 40)
        assert msgs == [{"ts": "1", "text": "hi"}]
        쉰횟수 = sum(1 for 초 in clock.sleeps if 초 == pytest.approx(settings.history_read_pause_sec))
        assert 쉰횟수 >= 1

    def test_다_비었는데_구간_안_메시지가_있으면_판정불가_예외를_낸다(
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

    def test_확인조회_최신_메시지가_구간보다_오래되면_빈_목록을_돌려준다(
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

    def test_확인조회가_실패하면_판정불가로_남긴다(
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

    def test_최신글이_창보다_오래됐으면_조용한_채널로_보고_빈_목록을_준다(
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

    def test_최신글이_창_안인데_비어오면_여전히_판정불가다(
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

    def test_창이_한_페이지를_넘으면_최신부터_커서로_이어_읽는다(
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

    def test_페이지_상한에서_멈춘다(self, settings: RuntimeSettings) -> None:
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
    def test_add_실패해도_조용히_넘긴다(self) -> None:
        client = FakeWebClient()
        client._raise_on_reaction_add.add("eyes")
        marker = ReactionMarker(client)
        marker.mark_processing("C1", "1.0")  # must not raise
        assert client.reaction_add_calls == []

    def test_ReactionPort_를_만족한다(self) -> None:
        """Review calls clear_processing through this object, and a missing method only fails at runtime."""
        assert isinstance(ReactionMarker(FakeWebClient()), ReactionPort)

    def test_clear_processing은_눈_표식을_뗀다(self) -> None:
        client = FakeWebClient()
        marker = ReactionMarker(client)
        marker.clear_processing("C1", "1.0")
        assert client.reaction_remove_calls == [("C1", "1.0", "eyes")]

    def test_clear_waiting은_모래시계_표식을_뗀다(self) -> None:
        client = FakeWebClient()
        marker = ReactionMarker(client)
        marker.clear_waiting("C1", "1.0")
        assert client.reaction_remove_calls == [("C1", "1.0", "hourglass")]

    def test_mark_done은_미완료_표식을_떼고_체크를_단다(self) -> None:
        client = FakeWebClient()
        marker = ReactionMarker(client)
        marker.mark_done("C1", "1.0")
        removed = {name for _, _, name in client.reaction_remove_calls}
        assert removed == set(STALE_ON_SETTLE)
        assert client.reaction_add_calls == [("C1", "1.0", "white_check_mark")]

    def test_mark_silent은_눈을_떼고_zipper를_단다(self) -> None:
        client = FakeWebClient()
        marker = ReactionMarker(client)
        marker.mark_silent("C1", "1.0")
        assert client.reaction_add_calls == [("C1", "1.0", SILENT_MARK_EMOJI)]

    def test_mark_resolved_like는_미완료_표식을_전부_떼고_새_표식을_단다(self) -> None:
        client = FakeWebClient()
        marker = ReactionMarker(client)
        marker.mark_resolved_like("C1", "1.0", "white_check_mark")
        removed = {name for _, _, name in client.reaction_remove_calls}
        assert removed == set(STALE_ON_SETTLE)
        assert client.reaction_add_calls == [("C1", "1.0", "white_check_mark")]

    def test_already_handled은_완료표식이_있을때만_참이다(self) -> None:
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


class 펜스를_가르는_분할기(ContentSplitter):
    """Cuts at the opening fence so the split is damaged."""

    def split_for_blocks(self, text: str, limit: int | None = None) -> list[str]:
        head, _, tail = text.partition("\n```\n")
        return [head, tail] if tail else [text.rsplit("\n```", 1)[0]]


class TestMessagePublisher:
    def test_평문_채널은_mrkdwn으로_낮춰_스레드에_올린다(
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

    def test_게시_영수증은_스레드_부모가_아니라_올린_메시지_ts_를_담는다(
        self, settings, markdown, verifier, block_builder
    ) -> None:
        """Storing the parent ts as the reply ts makes a parent-targeted review pick the wrong reply."""

        class 두조각(ContentSplitter):
            def chunk(self, text: str, size: int | None = None) -> list[str]:
                return ["앞 조각", "뒤 조각"]

        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        client.queue_post({"ts": "222.000000"})
        pub = make_publisher(
            client, settings, markdown, 두조각(settings, block_builder), verifier, block_builder
        )
        receipt = pub.post_receipt("C1", "100.0", "본문", rich=False)
        assert receipt is not None
        assert receipt.parent_ts == "100.0"
        assert receipt.message_ts == ("111.000000", "222.000000")

    def test_게시_영수증은_csv_를_뺀_실제_게시_본문을_담는다(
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

    def test_DM_게시_영수증의_첫_메시지는_스레드_부모와_같다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        receipt = pub.post_receipt("D1", "100.0", "안녕", rich=False)
        assert receipt is not None
        assert receipt.parent_ts == "111.000000"
        assert receipt.message_ts == ("111.000000",)

    def test_스레드_없이_채널에_올리면_첫_조각의_ts_를_돌려준다(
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

    def test_DM은_스레드로_접지_않는다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        pub.post("D1", "100.0", "안녕", rich=False)
        _, kwargs = client.calls[0]
        assert "thread_ts" not in kwargs

    def test_flat_채널은_스레드로_접지_않고_채널에_바로_올린다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        parent_ts = pub.post("C1", "100.0", "본문", rich=False, flat=True)
        _, kwargs = client.calls[0]
        assert "thread_ts" not in kwargs
        assert parent_ts == "111.000000"

    def test_flat이_아니면_여전히_스레드에_접는다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        pub.post("C1", "100.0", "본문", rich=False, flat=False)
        _, kwargs = client.calls[0]
        assert kwargs["thread_ts"] == "100.0"

    def test_csv_코드블록은_본문대신_BOM_파일로_올린다(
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

    def test_csv가_아닌_코드블록은_본문에_그대로_둔다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        pub.post("C1", "100.0", "코드:\n```python\nprint(1)\n```", rich=False)
        assert not [k for k in client.calls if k[0] == "files_upload_v2"]

    def test_csv_업로드가_실패하면_본문으로_되돌려_올린다(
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

    def test_리치_채널은_markdown_블록으로_넘긴다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        pub.post("C1", "100.0", "본문입니다", rich=True)
        _, kwargs = client.calls[0]
        assert kwargs["blocks"][0] == {"type": "markdown", "text": "본문입니다"}

    def test_리치_표기가_거절되면_평문으로_낮춰_재발신한다(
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

    def test_블록_수_한도면_더_잘게_나눠_리치로_다시_보낸다(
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
        재발신 = client.calls[1:]
        assert len(재발신) >= 2
        assert all("blocks" in kwargs for _, kwargs in 재발신)
        보낸_본문 = "".join(kwargs["blocks"][0]["text"] for _, kwargs in 재발신)
        assert "제목0" in 보낸_본문 and "제목39" in 보낸_본문
        assert any(a.get("kind") == "blocks_resplit" for a in audit)

    def test_더_나눌_수_없으면_평문으로_낮춘다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        """A single-line body cannot be split further, so retrying rich would loop on the same rejection."""
        client = FakeWebClient()
        client.queue_post(SlackApiError("invalid_blocks", BLOCK_LIMIT_ERRORS))
        client.queue_post({"ts": "222.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        pub.post("C1", "100.0", "한 줄뿐인 본문", rich=True)
        assert "blocks" not in client.calls[-1][1]

    def test_분할_점검_실패를_걸린_줄과_함께_남긴다(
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
        pub._splitter = 펜스를_가르는_분할기(settings, block_builder)
        pub.post("C1", "100.0", "설명\n```python\nprint(1)\n```", rich=True)
        (기록,) = [a for a in audit if a.get("kind") == "split_broken"]
        assert 기록["problems"] == ["0번 조각 코드블록 펜스 짝 안 맞음"]
        (근거,) = 기록["evidence"]
        assert 근거["line_no"] == 2
        assert "```python" in 근거["excerpt"]

    def test_조각_전송_중_실패하면_부분전달_안내를_붙이고_예외를_낸다(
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

    def test_조각이_올라간_뒤_실패는_부분_게시_예외로_구분한다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        long_text = "\n".join(f"줄{i}" for i in range(2000))
        client.queue_post({"ts": "1.000000"})
        client.queue_post(SlackApiError("some_other_error"))
        client.queue_post({"ts": "2.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        with pytest.raises(PartialPostError) as 예외:
            pub.post("C1", "100.0", long_text, rich=False)
        assert 예외.value.sent == 1

    def test_첫_조각부터_실패하면_부분_게시가_아니다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_post(SlackApiError("some_other_error"))
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        with pytest.raises(SlackError) as 예외:
            pub.post("C1", "100.0", "짧은 답", rich=False)
        assert not isinstance(예외.value, PartialPostError)

    def test_실행모델_표기는_rich_채널에서만_붙는다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        assert pub.apply_elapsed_model_line("답변", "claude-opus-5", rich=False) == "답변"
        out = pub.apply_elapsed_model_line("답변", "claude-opus-5", rich=True)
        assert out == "답변\n> 주 실행모델 : claude-opus-5"

    def test_실행모델_표기는_기존_줄을_지우고_다시_붙인다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        before = "답변\n> 주 실행모델 : old-model"
        out = pub.apply_elapsed_model_line(before, "new-model", rich=True)
        assert out == "답변\n> 주 실행모델 : new-model"




class Test이모지실패_흔적:
    """Swallowing every failure makes "the call failed" and "the call never happened" indistinguishable."""

    def _marker(self, failing: str):
        class 실패하는클라이언트:
            def reactions_add(self, **kwargs):
                if failing == "add":
                    raise RuntimeError("no_reaction")

            def reactions_remove(self, **kwargs):
                if failing == "remove":
                    raise RuntimeError("no_reaction")

        return ReactionMarker(실패하는클라이언트())

    @pytest.mark.parametrize("동작", ["add", "remove"])
    def test_실패_사유가_기록된다(self, 동작: str, caplog) -> None:
        marker = self._marker(동작)
        with caplog.at_level(logging.DEBUG, logger="slack_cli_agent.slack.reactions"):
            getattr(marker, 동작)("C1", "100.0", "mag")
        assert any("no_reaction" in r.getMessage() for r in caplog.records)

    def test_성공하면_아무것도_안_남긴다(self, caplog) -> None:
        marker = self._marker("add")
        with caplog.at_level(logging.DEBUG, logger="slack_cli_agent.slack.reactions"):
            marker.remove("C1", "100.0", "mag")
        assert caplog.records == []


class Test빈본문게시:
    """An empty body makes split_for_blocks return nothing, so a silent skip would look like success."""

    def test_리치_채널에서_빈_본문이면_경고를_남기고_안_보낸다(
        self, settings, markdown, splitter, verifier, block_builder, caplog
    ) -> None:
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        with caplog.at_level(logging.WARNING):
            assert pub.post("C1", "100.0", "", rich=True) is None
        assert client.calls == []
        assert any("빈 본문" in r.getMessage() for r in caplog.records)

    def test_보낼_내용이_있으면_경고가_안_남는다(
        self, settings, markdown, splitter, verifier, block_builder, caplog
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        with caplog.at_level(logging.WARNING):
            pub.post("C1", "100.0", "본문", rich=True)
        assert caplog.records == []


class Test메시지갱신:
    """Update touches a single ts, so a correction that does not fit is rejected instead of truncated."""

    def test_리치_채널은_markdown_블록으로_갱신한다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        종류 = pub.update("C1", "100.0", "## 제목\n\n본문", rich=True)
        assert 종류 == ["markdown"]
        kind, kwargs = client.calls[0]
        assert kind == "chat_update"
        assert kwargs["ts"] == "100.0"
        assert kwargs["blocks"][0]["text"] == "## 제목\n\n본문"

    def test_말미_인용줄은_context_블록으로_내린다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        """Update must use the same render as post, or a correction changes how the message looks."""
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        종류 = pub.update("C1", "100.0", "본문\n> 주 실행모델 : m", rich=True)
        assert 종류 == ["markdown", "context"]

    def test_평문_채널은_mrkdwn으로_낮춘다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        assert pub.update("C1", "100.0", "**굵게**", rich=False) == []
        _, kwargs = client.calls[0]
        assert kwargs["text"] == "*굵게*"
        assert "blocks" not in kwargs

    def test_한_메시지에_안_들어가면_갱신하지_않는다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        긴본문 = "\n\n".join(["가" * 3000] * 6)
        with pytest.raises(SlackError) as 오류:
            pub.update("C1", "100.0", 긴본문, rich=True)
        assert "조각" in str(오류.value)
        assert client.calls == []

    def test_빈_교정본은_갱신하지_않는다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        pub = make_publisher(client, settings, markdown, splitter, verifier, block_builder)
        with pytest.raises(SlackError):
            pub.update("C1", "100.0", "   ", rich=True)
        assert client.calls == []

    def test_블록_거부는_평문으로_낮춰_다시_갱신한다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        """Losing the whole correction is worse than landing it without formatting."""
        client = FakeWebClient()
        client.queue_update(SlackApiError("invalid_blocks"))
        기록: list = []
        pub = make_publisher(
            client, settings, markdown, splitter, verifier, block_builder, audit=기록
        )
        assert pub.update("C1", "100.0", "**굵게**", rich=True) == []
        kinds = [kind for kind, _ in client.calls]
        assert kinds == ["chat_update", "chat_update"]
        _, retry = client.calls[1]
        assert "blocks" not in retry
        assert retry["text"] == "*굵게*"
        assert [a["kind"] for a in 기록] == ["blocks_rejected"]

    def test_평문_갱신도_실패하면_감사에_남기고_예외를_낸다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        client = FakeWebClient()
        client.queue_update(SlackApiError("invalid_blocks"))
        client.queue_update(RuntimeError("cant_update_message"))
        기록: list = []
        pub = make_publisher(
            client, settings, markdown, splitter, verifier, block_builder, audit=기록
        )
        with pytest.raises(SlackError):
            pub.update("C1", "100.0", "본문", rich=True)
        assert [a["kind"] for a in 기록] == ["blocks_rejected", "post_failed"]
        assert 기록[-1]["error"] == "cant_update_message"

    def test_갱신_실패는_감사에_남는다(
        self, settings, markdown, splitter, verifier, block_builder
    ) -> None:
        """A silently dropped update makes the review report claim a fix that never landed."""
        client = FakeWebClient()
        client.queue_update(RuntimeError("cant_update_message"))
        기록: list = []
        pub = make_publisher(
            client, settings, markdown, splitter, verifier, block_builder, audit=기록
        )
        with pytest.raises(SlackError):
            pub.update("C1", "100.0", "본문", rich=True)
        assert 기록 and 기록[0]["error"] == "cant_update_message"


class TestSlackGateway:
    def test_등록한_핸들러_전부에게_이벤트를_분배한다(self) -> None:
        gateway = SlackGateway(client=FakeWebClient())
        received: list[tuple[str, Mapping[str, Any]]] = []
        gateway.on("app_mention", lambda e: received.append(("a", e)))
        gateway.on("app_mention", lambda e: received.append(("b", e)))
        event = {"channel": "C1"}
        gateway.dispatch("app_mention", event)
        assert received == [("a", event), ("b", event)]

    def test_등록되지_않은_이벤트타입은_아무_일도_하지_않는다(self) -> None:
        """A handler of another type is the observation point; absence of side effects alone proves nothing."""
        gateway = SlackGateway(client=FakeWebClient())
        받은것: list[Mapping[str, Any]] = []
        gateway.on("app_mention", 받은것.append)
        gateway.dispatch("reaction_added", {"reaction": "dango"})
        assert 받은것 == []

    def test_핸들러_개수를_센다(self) -> None:
        gateway = SlackGateway(client=FakeWebClient())
        assert gateway.handler_count("message") == 0
        gateway.on("message", lambda e: None)
        assert gateway.handler_count("message") == 1


class TestSlackGatewayConnection:
    def test_events_api_payload_를_이벤트_타입으로_분배한다(self) -> None:
        gateway = SlackGateway(client=FakeWebClient())
        received: list[Mapping[str, Any]] = []
        gateway.on("app_mention", received.append)
        gateway.handle_events_api({"event": {"type": "app_mention", "channel": "C1"}})
        assert received == [{"type": "app_mention", "channel": "C1"}]

    def test_event_가_없는_payload_는_아무_일도_하지_않는다(self) -> None:
        """The handler on the empty type catches an implementation that dispatches an empty event."""
        gateway = SlackGateway(client=FakeWebClient())
        받은것: list[Mapping[str, Any]] = []
        gateway.on("app_mention", 받은것.append)
        gateway.on("", 받은것.append)
        gateway.handle_events_api({})
        gateway.handle_events_api({"event": {}})
        assert 받은것 == []

    def test_핸들러_예외가_밖으로_나가지_않고_기록된다(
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

    def test_앱_멘션은_INFO_로_남긴다(self, caplog: pytest.LogCaptureFixture) -> None:
        gateway = SlackGateway(client=FakeWebClient())
        with caplog.at_level(logging.INFO):
            gateway.handle_events_api(
                {"event": {"type": "app_mention", "channel": "C1", "ts": "1.0", "bot_id": "B1"}}
            )
        기록 = [r for r in caplog.records if r.levelno == logging.INFO and "이벤트 수신" in r.getMessage()]
        assert len(기록) == 1
        assert "C1" in 기록[0].getMessage() and "1.0" in 기록[0].getMessage()

    def test_소유자_message_는_본문_없이_payload_구조만_INFO_로_남긴다(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        gateway = SlackGateway(client=FakeWebClient())
        event = {
            "type": "message", "channel": "C1", "ts": "3.0", "user": "U07CEJAV8",
            "text": "비밀 본문", "client_msg_id": "abc-1", "team": "T1",
            "blocks": [{"type": "rich_text"}],
        }
        with caplog.at_level(logging.INFO):
            gateway.handle_events_api({"event": event, "type": "events_api"})
        기록 = [r.getMessage() for r in caplog.records if "소유자 이벤트 구조" in r.getMessage()]
        assert len(기록) == 1
        assert "client_msg_id=abc-1" in 기록[0] and "team=있음" in 기록[0]
        assert "user_profile=없음" in 기록[0] and "rich_text" in 기록[0]
        assert "비밀 본문" not in 기록[0]

    def test_다른_사용자_message_는_구조_로그를_남기지_않는다(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        gateway = SlackGateway(client=FakeWebClient())
        with caplog.at_level(logging.INFO):
            gateway.handle_events_api({"event": {"type": "message", "channel": "C1", "user": "U1"}})
        assert not [r for r in caplog.records if "소유자 이벤트 구조" in r.getMessage()]

    def test_봇_명의_message_는_INFO_사람_message_는_INFO_로_남기지_않는다(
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

    def test_토큰이_비어_있으면_연결하지_않는다(self) -> None:
        gateway = SlackGateway(client=FakeWebClient())
        with pytest.raises(ConfigError):
            gateway.start("")

    def test_주입한_연결기를_게이트웨이와_토큰으로_부른다(self) -> None:
        seen: list[tuple[object, str]] = []
        gateway = SlackGateway(
            client=FakeWebClient(), connector=lambda gw, token: seen.append((gw, token))
        )
        gateway.start("xapp-1-token")
        assert seen == [(gateway, "xapp-1-token")]


class TestSlackGateway연결성공로그:
    """Without a success line, a live connection and a dead one look the same in the log."""

    def test_연결되면_워크스페이스와_봇과_프로필이_담긴_로그를_남긴다(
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

    def test_auth_test가_실패해도_예외_없이_확인_안_됨으로_남는다(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class BrokenClient:
            def auth_test(self) -> dict:
                raise RuntimeError("네트워크 장애")

        gateway = SlackGateway(client=BrokenClient(), profile_name="example")
        with caplog.at_level(logging.INFO):
            gateway.log_connected()
        assert any("확인 안 됨" in r.message for r in caplog.records)

    def test_재연결_로그는_최초_연결과_문구가_다르다(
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

    def test_토큰이_로그에_안_남는다(self, caplog: pytest.LogCaptureFixture) -> None:
        client = FakeWebClient()
        client.auth_test_response = {"team": "테스트팀", "user": "봇계정"}
        gateway = SlackGateway(client=client)
        with caplog.at_level(logging.INFO):
            gateway.log_connected()
        assert not any("xoxb-" in r.message or "xapp-" in r.message for r in caplog.records)


class Test연결_상태_전환_감지:
    """Logging every poll of is_connected() would hide the moment the socket actually connects."""

    def test_최초_연결에서_initial을_낸다(self) -> None:
        from slack_cli_agent.slack.gateway import ConnectionEdgeDetector

        detector = ConnectionEdgeDetector()
        assert detector.on_poll(True) == "initial"

    def test_연결된_채로_반복_확인해도_다시_안_낸다(self) -> None:
        from slack_cli_agent.slack.gateway import ConnectionEdgeDetector

        detector = ConnectionEdgeDetector()
        assert detector.on_poll(True) == "initial"
        assert detector.on_poll(True) is None
        assert detector.on_poll(True) is None

    def test_끊긴_뒤_다시_붙으면_reconnect를_낸다(self) -> None:
        from slack_cli_agent.slack.gateway import ConnectionEdgeDetector

        detector = ConnectionEdgeDetector()
        assert detector.on_poll(True) == "initial"
        assert detector.on_poll(False) is None
        assert detector.on_poll(False) is None
        assert detector.on_poll(True) == "reconnect"

    def test_연결_전에는_아무것도_안_낸다(self) -> None:
        from slack_cli_agent.slack.gateway import ConnectionEdgeDetector

        detector = ConnectionEdgeDetector()
        assert detector.on_poll(False) is None




@pytest.fixture
def gate() -> ResponseGate:
    return ResponseGate()


class TestEventListener:
    def test_app_mention은_항상_컨텍스트를_만든다(self, gate: ResponseGate) -> None:
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "1.0", "text": "<@U_BOT> 안녕"}
        ctx = listener.from_app_mention(event)
        assert isinstance(ctx, RequestContext)
        assert ctx.unaddressed is False
        assert ctx.thread_ts == "1.0"

    def test_언퍼얼_첨부를_컨텍스트에_싣는다(self, gate: ResponseGate) -> None:
        """Slack unfurls a pasted link into event['attachments'], the only body for an unreadable channel."""
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        att = [{"from_url": "https://x.slack.com/archives/C9/p1", "text": "저쪽 본문"}]
        event = {"channel": "C1", "user": "U1", "ts": "1.0", "text": "<@U_BOT> 봐",
                 "attachments": att}
        assert listener.from_app_mention(event).unfurl_attachments == tuple(att)
        msg = {"channel": "C1", "user": "U1", "ts": "2.0", "text": "<@U_BOT> 봐",
               "attachments": att, "channel_type": "im"}
        assert listener.from_message(msg).unfurl_attachments == tuple(att)

    def test_첨부가_없으면_빈_튜플이다(self, gate: ResponseGate) -> None:
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "1.0", "text": "<@U_BOT> 안녕"}
        assert listener.from_app_mention(event).unfurl_attachments == ()

    def test_user_없이_bot_id만_온_멘션은_bots_info로_사용자를_찾는다(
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
        assert listener.from_app_mention(event).user == "U_CTRL"
        assert listener.from_app_mention(event).user == "U_CTRL"
        assert [name for name, _ in client.calls] == ["bots_info"]

    def test_bots_info가_실패하면_사용자는_비어_있다(self, gate: ResponseGate) -> None:
        class FailingClient(FakeWebClient):
            def bots_info(self, **kwargs: Any) -> dict:
                raise RuntimeError("ratelimited")

        listener = EventListener(FailingClient(), ChannelRegistry(Path("/nonexistent.json")), gate,
                                 identity=fake_identity())
        event = {"channel": "C1", "bot_id": "B_CTRL", "ts": "1.0", "text": "<@U_BOT> 봐줘"}
        assert listener.from_app_mention(event).user == ""

    def test_bots_info_일시_실패는_그_자리에서_한_번_더_물어_복원한다(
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
        assert listener.from_app_mention(event).user == "U_CTRL"
        assert listener.from_app_mention(event).user == "U_CTRL"
        assert [name for name, _ in client.calls] == ["bots_info", "bots_info"]

    def test_bots_info_연속_실패는_간격을_두고_다시_묻고_성공은_캐시한다(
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
        assert listener.from_app_mention(event).user == ""
        assert len(client.calls) == 2
        now[0] += 30
        assert listener.from_app_mention(event).user == ""
        assert len(client.calls) == 2
        client.down = False
        now[0] += 31
        assert listener.from_app_mention(event).user == "U_CTRL"
        assert len(client.calls) == 3
        assert listener.from_app_mention(event).user == "U_CTRL"
        assert len(client.calls) == 3

    def test_bots_info_실패는_경고_로그로_남긴다(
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

    def test_DM_메시지는_바로_컨텍스트가_된다(self, gate: ResponseGate) -> None:
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "D1", "user": "U1", "ts": "1.0", "text": "안녕",
                 "channel_type": "im"}
        ctx = listener.from_message(event)
        assert ctx is not None
        assert ctx.is_direct_message is True

    def test_봇_자신의_메시지는_거른다(self, gate: ResponseGate) -> None:
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "D1", "user": "U_BOT", "ts": "1.0", "text": "안녕",
                 "channel_type": "im", "bot_id": "B1"}
        assert listener.from_message(event) is None

    def test_멘션이_있는_채널_메시지는_app_mention이_이미_받으므로_거른다(
        self, gate: ResponseGate
    ) -> None:
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0",
                 "text": "<@U_BOT> 다시 봐줘"}
        assert listener.from_message(event) is None

    def test_등록안된_채널의_스레드_답글은_이름을_불러야만_받는다(
        self, gate: ResponseGate
    ) -> None:
        registry = ChannelRegistry(Path("/nonexistent.json"))
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0",
                 "text": "고마워"}
        assert listener.from_message(event) is None

    def test_answer_top_level_채널은_멘션없는_최상위글도_받는다(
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

    def test_answer_top_level이_꺼진_채널의_최상위글은_거른다(
        self, gate: ResponseGate, tmp_path: Path
    ) -> None:
        channels_file = tmp_path / "channels.json"
        channels_file.write_text('{"C1": {"answer_unaddressed": true}}', encoding="utf-8")
        registry = ChannelRegistry(channels_file)
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "text": "오늘 배포 어떻게 됐어"}
        assert listener.from_message(event) is None

    def test_answer_top_level_채널이라도_자기멘션_최상위글은_app_mention에_맡긴다(
        self, gate: ResponseGate, tmp_path: Path
    ) -> None:
        channels_file = tmp_path / "channels.json"
        channels_file.write_text('{"C1": {"answer_top_level": true}}', encoding="utf-8")
        registry = ChannelRegistry(channels_file)
        listener = EventListener(FakeWebClient(), registry, gate, identity=fake_identity())
        event = {"channel": "C1", "user": "U1", "ts": "2.0", "text": "<@U_BOT> 봐줘"}
        assert listener.from_message(event) is None

    def test_answer_top_level_채널에서_다른봇을_부른_최상위글은_그봇에_맡긴다(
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

    def test_answer_unaddressed가_켜진_채널에서_봇이_낀_스레드의_되물음답은_받는다(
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

    def test_채널에도_보낸_스레드_답글도_봇이_낀_스레드면_받는다(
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

    def test_표식만으로_물은_뒤_온_짧은_승인도_영속_플래그로_받는다(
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

    def test_영속_플래그가_없으면_질문어휘_없는_짧은_답은_거른다(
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

    def test_봇이_안_낀_스레드는_거른다(self, gate: ResponseGate, tmp_path: Path) -> None:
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

    def test_다른_봇만_말한_스레드는_이봇이_낀_것이_아니다(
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

    def test_이봇의_bot_id_로_말한_스레드는_낀_것이다(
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

    def test_리액션은_대상_이모지와_봇_자신의_답변일_때만_받는다(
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

    def test_item_user_가_없으면_받지_않는다(self, gate: ResponseGate) -> None:
        """A real reaction_added always carries item_user; accepting events without it fires on any message."""
        registry = ChannelRegistry(Path("/nonexistent.json"))
        client = FakeWebClient()
        listener = EventListener(client, registry, gate, identity=fake_identity())
        event = {"reaction": POSTMORTEM_EMOJI,
                 "item": {"type": "message", "channel": "C1", "ts": "1.0"},
                 "user": "U1"}
        assert listener.from_reaction(event, frozenset({POSTMORTEM_EMOJI})) is None
        assert client.calls == []

    def test_신원을_모르면_리액션을_받지_않는다(self, gate: ResponseGate) -> None:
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
    def test_스레드_기록을_화자표시가_붙은_기록으로_만든다(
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

    def test_파일을_붙여_보낸_말도_기록에_넣는다(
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

    def test_채널_참여_알림은_기록에_안_넣는다(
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

    def test_다른_봇의_말은_이봇의_이름으로_적히지_않는다(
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

    def test_공지문은_기록에서_제외한다(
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

    def test_with_history는_지난_대화가_없어도_화자_머리를_붙인다(
        self, settings: RuntimeSettings, notices: NoticeCatalog
    ) -> None:
        out = self._builder(settings, notices).with_history(
            "", CurrentMessage(ts="1700000000.000001", user="U1", raw_text="지금 말", body="지금 말")
        )
        assert out.startswith("[")
        assert "김철수" in out.splitlines()[0]
        assert out.endswith("지금 말")

    def test_with_history는_지난_대화를_앞에_붙이고_다시_답하지_말라고_못박는다(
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

    def test_with_history는_짧은_질문을_직전_주제에서_해석하라고_현재_발언_바로_앞에_적는다(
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

    def test_현재_발언_머리는_대화록_줄과_같은_형식이다(
        self, settings: RuntimeSettings, notices: NoticeCatalog
    ) -> None:
        builder = self._builder(settings, notices)
        head = builder.tag_current(
            CurrentMessage(ts="1700000000.000001", user="U1", raw_text="<@U9> 봐라", body="<@U9> 봐라")
        ).splitlines()[0]
        assert re.match(r"^\[\d\d:\d\d:\d\d .+ -> .+\]$", head), head

    def test_with_history는_머리없는_문자열을_거부한다(
        self, settings: RuntimeSettings, notices: NoticeCatalog
    ) -> None:
        # A bare body used to pass straight through.
        with pytest.raises(TypeError):
            self._builder(settings, notices).with_history("", "지금 말")  # type: ignore[arg-type]




class TestAttachmentStore:
    def test_첨부를_내려받아_저장한다(self, tmp_path: Path) -> None:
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

    def test_토큰이_없으면_건너뛴다(self, tmp_path: Path) -> None:
        store = AttachmentStore(
            attach_dir=tmp_path / "attach",
            token_provider=lambda: "",
            downloader=lambda url, token: DownloadResult("image/png", b"x"),
        )
        saved = store.save({"ts": "1", "files": [{"name": "a.png", "url_private_download": "u"}]})
        assert saved == []

    def test_권한없는_로그인화면이_돌아오면_건너뛴다(self, tmp_path: Path) -> None:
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

    def test_상한을_넘는_첨부는_건너뛴다(self, tmp_path: Path) -> None:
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

    def test_attach_dir이_상대경로여도_local_path는_절대경로다(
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

    def test_저장_실패는_그_파일만_건너뛴다(self, tmp_path: Path) -> None:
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

    def test_cleanup은_보관기한이_지난_파일을_지운다(self, tmp_path: Path) -> None:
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
        지운수 = store.cleanup(now=old_time + 3600 * 2)
        assert not old_file.exists()
        assert not sub.exists()
        assert 지운수 == 1

    def test_cleanup은_지운_건수를_돌려준다(self, tmp_path: Path) -> None:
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

    def test_cleanup은_실패를_삼키지_않고_기록한다(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Passing silently makes a permission failure look like a normal clean run."""
        import os

        attach_dir = tmp_path / "attach"
        sub = attach_dir / "1700000000.0"
        sub.mkdir(parents=True)
        오래된파일 = sub / "old.png"
        오래된파일.write_bytes(b"x")
        os.utime(오래된파일, (0, 0))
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


class Test완료_표식은_미완료_표식을_전부_지운다:
    """Two processes add unfinished marks, so a final mark clearing only one leaves the other behind."""

    def _removed(self, method: str) -> set[str]:
        client = FakeWebClient()
        getattr(ReactionMarker(client), method)("C1", "1.0")
        return {name for _, _, name in client.reaction_remove_calls}

    def test_mark_done이_모래시계도_지운다(self) -> None:
        assert "hourglass" in self._removed("mark_done")

    def test_mark_silent이_모래시계도_지운다(self) -> None:
        assert "hourglass" in self._removed("mark_silent")

    def test_mark_watch가_모래시계도_지운다(self) -> None:
        assert "hourglass" in self._removed("mark_watch")

    def test_실패했던_요청이_성공하면_실패_표식도_지운다(self) -> None:
        """A leftover x after a successful retry reads as a failure."""
        assert "x" in self._removed("mark_done")

    def test_mark_failed는_자기가_달_표식을_지우지_않는다(self) -> None:
        """x is both an unfinished mark and the failure mark, so it is not removed and re-added."""
        assert self._removed("mark_failed") == {"eyes", "hourglass", WATCH_MARK_EMOJI}


class Test감시표식도_정리_대상이다:
    """The watch mark is an unfinished mark, so removal is centralized instead of left to each caller."""

    def test_완료표식이_감시표식을_뗀다(self) -> None:
        client = FakeWebClient()
        ReactionMarker(client).mark_done("C1", "1.0")
        removed = {name for _, _, name in client.reaction_remove_calls}
        assert WATCH_MARK_EMOJI in removed

    def test_실패표식이_감시표식을_뗀다(self) -> None:
        client = FakeWebClient()
        ReactionMarker(client).mark_failed("C1", "1.0")
        removed = {name for _, _, name in client.reaction_remove_calls}
        assert WATCH_MARK_EMOJI in removed

    def test_감시표식을_달_때는_자기를_안_뗀다(self) -> None:
        """Removing and re-adding the same mark would only spend one more Slack call."""
        client = FakeWebClient()
        ReactionMarker(client).mark_watch("C1", "1.0")
        removed = {name for _, _, name in client.reaction_remove_calls}
        assert WATCH_MARK_EMOJI not in removed
        assert client.reaction_add_calls == [("C1", "1.0", WATCH_MARK_EMOJI)]

    def test_미완료_판정_집합은_원본_그대로다(self) -> None:
        """Widening the recovery-scan set would re-run watch-delegated requests as recovery targets."""
        assert WATCH_MARK_EMOJI not in UNFINISHED_EMOJI
        assert UNFINISHED_EMOJI | {WATCH_MARK_EMOJI} == STALE_ON_SETTLE


class Test감시표식_제거_실패는_운영_로그에_남는다:
    """Slack also raises no_reaction when the emoji was never there, which is not a removal failure."""

    class 일부실패클라이언트:
        def __init__(self, 실패이름: str, 사유: str = "ratelimited") -> None:
            self.실패이름 = 실패이름
            self.사유 = 사유
            self.removed: list[str] = []
            self.added: list[str] = []

        def reactions_remove(self, *, channel: str, timestamp: str, name: str) -> None:
            if name == self.실패이름:
                raise RuntimeError(self.사유)
            self.removed.append(name)

        def reactions_add(self, *, channel: str, timestamp: str, name: str) -> None:
            self.added.append(name)

    def test_감시표식만_제거_실패하면_경고를_남긴다(self, caplog) -> None:
        client = self.일부실패클라이언트(WATCH_MARK_EMOJI)
        with caplog.at_level(logging.WARNING, logger="slack_cli_agent.slack.reactions"):
            ReactionMarker(client).mark_done("C1", "1.0")

        assert client.added == ["white_check_mark"]
        경고 = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert 경고, "감시 표식이 남았는데 운영 로그에 아무 흔적이 없다"
        assert any(WATCH_MARK_EMOJI in r.getMessage() for r in 경고)

    def test_없어서_난_오류는_경고가_아니다(self, caplog) -> None:
        """no_reaction means the emoji was never there, so the goal is already met."""
        client = self.일부실패클라이언트(WATCH_MARK_EMOJI, 사유="no_reaction")
        with caplog.at_level(logging.WARNING, logger="slack_cli_agent.slack.reactions"):
            ReactionMarker(client).mark_done("C1", "1.0")

        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    def test_다_지워지면_경고가_없다(self, caplog) -> None:
        client = self.일부실패클라이언트("없는이름")
        with caplog.at_level(logging.WARNING, logger="slack_cli_agent.slack.reactions"):
            ReactionMarker(client).mark_failed("C1", "1.0")

        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    def test_remove가_제거_여부를_돌려준다(self) -> None:
        """Callers cannot retry or warn unless removal reports failure."""
        client = self.일부실패클라이언트(WATCH_MARK_EMOJI)
        marker = ReactionMarker(client)
        assert marker.remove("C1", "1.0", "eyes") is True
        assert marker.remove("C1", "1.0", WATCH_MARK_EMOJI) is False

    def test_no_reaction이면_제거된_것으로_본다(self) -> None:
        client = self.일부실패클라이언트(WATCH_MARK_EMOJI, 사유="no_reaction")
        assert ReactionMarker(client).remove("C1", "1.0", WATCH_MARK_EMOJI) is True


class Test제거_한번_실패하면_재시도한다:
    """reactions_remove fails transiently under load, and without a retry the stale mark stays forever."""

    class 첫호출만실패클라이언트:
        def __init__(self, 실패이름: str) -> None:
            self.실패이름 = 실패이름
            self.call_count: dict[str, int] = {}
            self.removed: list[str] = []
            self.added: list[str] = []

        def reactions_remove(self, *, channel: str, timestamp: str, name: str) -> None:
            self.call_count[name] = self.call_count.get(name, 0) + 1
            if name == self.실패이름 and self.call_count[name] == 1:
                raise RuntimeError("ratelimited")
            self.removed.append(name)

        def reactions_add(self, *, channel: str, timestamp: str, name: str) -> None:
            self.added.append(name)

    def test_일시_실패는_재시도로_지워지고_경고가_없다(self, caplog) -> None:
        client = self.첫호출만실패클라이언트("eyes")
        with caplog.at_level(logging.WARNING, logger="slack_cli_agent.slack.reactions"):
            ReactionMarker(client).mark_done("C1", "1.0")

        assert "eyes" in client.removed
        assert client.call_count["eyes"] == 2
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
        assert client.added == ["white_check_mark"]
