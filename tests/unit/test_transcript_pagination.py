"""Thread replies beyond one page are collected through the cursor.

conversations_replies returns one page at a time, newest page first, with the parent repeated on every page;
without following has_more/next_cursor part of the thread is lost.
"""

from __future__ import annotations

from typing import Any

import pytest
from identity_support import fake_identity
from slack_replies_support import ThreadRepliesClient

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.observability.notices import NoticeCatalog
from slack_cli_agent.slack.transcript import TranscriptBuilder


class page_client:

    def __init__(self, pages: list[dict[str, Any]]) -> None:
        self._pages = pages
        self.calls: list[str] = []

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        cursor = kwargs.get("cursor", "")
        self.calls.append(cursor)
        for page in self._pages:
            if page.get("_cursor", "") == cursor:
                return {k: v for k, v in page.items() if not k.startswith("_")}
        return {"messages": []}

    def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        return self.conversations_replies(**kwargs)


def building(client: Any, **settings: Any) -> TranscriptBuilder:
    return TranscriptBuilder(
        client,
        RuntimeSettings(**settings),
        NoticeCatalog(),
        name_resolver=lambda uid: {"U1": "김철수"}.get(uid, ""),
        identity=fake_identity(),
        bot_display_name="테스트봇",
    )


def _msg(ts: str, text: str) -> dict[str, Any]:
    return {"ts": ts, "user": "U1", "text": text}


class TestReplyPagination:
    def test_multi_page_replies_all_go_into_body(self) -> None:
        pages = [
            {
                "_cursor": "",
                "messages": [_msg("1700000000.000001", "첫째줄")],
                "has_more": True,
                "response_metadata": {"next_cursor": "c2"},
            },
            {
                "_cursor": "c2",
                "messages": [_msg("1700000000.000002", "둘째줄")],
                "has_more": True,
                "response_metadata": {"next_cursor": "c3"},
            },
            {
                "_cursor": "c3",
                "messages": [_msg("1700000000.000003", "마지막줄")],
                "has_more": False,
            },
        ]
        client = page_client(pages)
        read = building(client).read_thread("C1", "1700000000.000001", None)
        assert read.read_ok is True
        assert "첫째줄" in read.body
        assert "둘째줄" in read.body
        assert "마지막줄" in read.body
        assert client.calls == ["", "c2", "c3"]

    def test_stops_when_exceeding_the_page_upper_bound(self) -> None:
        pages = [
            {
                "_cursor": "",
                "messages": [_msg("1700000000.000001", "무한")],
                "has_more": True,
                "response_metadata": {"next_cursor": ""},
            }
        ]
        client = page_client(pages)
        read = building(client, history_max_pages=3).read_thread("C1", "1700000000.000001", None)
        assert read.read_ok is True
        assert len(client.calls) == 1

    def test_latest_message_remains_after_truncation_even_if_newest_page_arrives_first(self) -> None:
        parent = _msg("1700000000.000001", "부모글")
        pages = [
            {
                "_cursor": "",
                "messages": [parent, _msg("1700000300.000001", "최신답글"), _msg("1700000200.000001", "중간답글")],
                "has_more": True,
                "response_metadata": {"next_cursor": "c2"},
            },
            {
                "_cursor": "c2",
                "messages": [parent, _msg("1700000100.000001", "오래된답글")],
                "has_more": False,
            },
        ]
        client = page_client(pages)
        builder = building(client, history_max_chars=60)
        read = builder.read_thread("C1", "1700000000.000001", None)
        assert "최신답글" in read.body
        assert "오래된답글" not in read.body
        assert read.body.startswith("[앞선 메시지 ")
        assert read.body.index("중간답글") < read.body.index("최신답글")

        full = building(client).read_thread("C1", "1700000000.000001", None)
        assert full.body.count("부모글") == 1
        assert not full.body.startswith("[앞선")
        order = [full.body.index(t) for t in ("부모글", "오래된답글", "중간답글", "최신답글")]
        assert order == sorted(order)

    def test_looks_up_only_once_as_before_when_there_is_one_page(self) -> None:
        pages = [{"_cursor": "", "messages": [_msg("1700000000.000001", "안녕")]}]
        client = page_client(pages)
        read = building(client).read_thread("C1", "1700000000.000001", None)
        assert "안녕" in read.body
        assert client.calls == [""]


class TestResumedTurnRead:
    def test_reads_only_what_follows_after_ts_in_one_call(self) -> None:
        thread = [_msg(f"{1700000000 + i}.000100", f"앞선 말 {i}") for i in range(197)]
        after_ts = thread[-1]["ts"]
        thread += [_msg(f"{1700000300 + i}.000100", f"새 말 {i}") for i in range(3)]
        client = ThreadRepliesClient(thread)
        body = building(client).thread_transcript("C1", thread[0]["ts"], None, after_ts=after_ts)
        assert "앞선 말" not in body
        assert all(f"새 말 {i}" in body for i in range(3))
        assert len(client.replies_calls) == 1

    @pytest.mark.parametrize("limit", [1, 10, 40])
    def test_every_reply_after_after_ts_is_read_across_pages(self, limit: int) -> None:
        thread = [_msg(f"{1700000000 + i}.000100", f"말 {i:03d}") for i in range(100)]
        client = ThreadRepliesClient(thread)
        builder = building(client, history_max_msgs=limit, history_max_pages=200)
        body = builder.thread_transcript("C1", thread[0]["ts"], None, after_ts=thread[20]["ts"])
        assert [i for i in range(21, 100) if f"말 {i:03d}" not in body] == []

    def test_after_ts_read_stops_at_the_page_upper_bound(self) -> None:
        thread = [_msg(f"{1700000000 + i}.000100", f"말 {i:03d}") for i in range(100)]
        client = ThreadRepliesClient(thread)
        builder = building(client, history_max_msgs=10, history_max_pages=3)
        builder.thread_transcript("C1", thread[0]["ts"], None, after_ts=thread[20]["ts"])
        assert len(client.replies_calls) == 3
