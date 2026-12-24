"""Merge the final answer into the file message a tool posted, instead of answering twice."""

from __future__ import annotations

from typing import Any

import pytest
from slack_replies_support import ThreadRepliesClient

from slack_cli_agent.slack.tool_post import SlackToolPostMerger

SELF_BOT = "B_SELF"


class FakeClient:
    def __init__(self, messages: list[dict[str, Any]], fail: bool = False) -> None:
        self.messages = messages
        self.fail = fail

    def conversations_replies(self, **_: Any) -> dict[str, Any]:
        if self.fail:
            raise OSError("boom")
        return {"messages": self.messages}


def _merger(messages, *, fail_read=False, fail_update=False):
    updates: list[tuple] = []
    audits: list[dict] = []

    def update(channel, ts, text, rich):
        if fail_update:
            raise OSError("cant_update_message")
        updates.append((channel, ts, text, rich))

    m = SlackToolPostMerger(
        FakeClient(messages, fail=fail_read),
        is_self=lambda msg: msg.get("bot_id") == SELF_BOT,
        update=update,
        audit=lambda **kw: audits.append(kw),
    )
    return m, updates, audits


PARENT = {"ts": "1000.000001", "user": "U_ASKER", "text": "CSV로 줘"}


def test_overwrites_answer_on_file_message_uploaded_by_self_this_turn() -> None:
    tool_post = {"ts": "1010.000100", "bot_id": SELF_BOT, "files": [{"id": "F1"}],
                 "text": "slack_thread_replies로 확인했습니다"}
    m, updates, audits = _merger([PARENT, tool_post])
    ts = m.merge("C1", "1000.000001", 1005.0, "총 163건입니다", True)
    assert ts == "1010.000100"
    assert updates == [("C1", "1010.000100", "총 163건입니다", True)]
    assert audits[0]["kind"] == "tool_post_merged"


def test_own_message_without_file_is_not_a_target() -> None:
    card = {"ts": "1010.000100", "bot_id": SELF_BOT, "text": "작업 중"}
    m, updates, _ = _merger([PARENT, card])
    assert m.merge("C1", "1000.000001", 1005.0, "답", True) is None
    assert updates == []


def test_another_bots_file_message_is_not_a_target() -> None:
    other = {"ts": "1010.000100", "bot_id": "B_OTHER", "files": [{"id": "F1"}]}
    m, updates, _ = _merger([PARENT, other])
    assert m.merge("C1", "1000.000001", 1005.0, "답", True) is None
    assert updates == []


def test_file_uploaded_before_turn_start_is_not_a_target() -> None:
    old = {"ts": "900.000100", "bot_id": SELF_BOT, "files": [{"id": "F1"}]}
    m, updates, _ = _merger([PARENT, old])
    assert m.merge("C1", "1000.000001", 1005.0, "답", True) is None
    assert updates == []


def test_multiple_ones_merge_into_most_recent() -> None:
    a = {"ts": "1010.000100", "bot_id": SELF_BOT, "files": [{"id": "F1"}]}
    b = {"ts": "1020.000100", "bot_id": SELF_BOT, "files": [{"id": "F2"}]}
    m, _, _ = _merger([PARENT, a, b])
    assert m.merge("C1", "1000.000001", 1005.0, "답", False) == "1020.000100"


def test_thread_parent_is_not_a_target() -> None:
    parent = {"ts": "1010.000001", "bot_id": SELF_BOT, "files": [{"id": "F1"}]}
    m, _, _ = _merger([parent])
    assert m.merge("C1", "1010.000001", 1005.0, "답", True) is None


def test_a_failed_lookup_returns_none_so_that_posting_proceeds_as_usual() -> None:
    m, _, _ = _merger([], fail_read=True)
    assert m.merge("C1", "1000.000001", 1005.0, "답", True) is None


def test_if_the_overwrite_fails_it_has_none_posted_separately_and_records() -> None:
    tool_post = {"ts": "1010.000100", "bot_id": SELF_BOT, "files": [{"id": "F1"}]}
    m, _, audits = _merger([PARENT, tool_post], fail_update=True)
    assert m.merge("C1", "1000.000001", 1005.0, "답", True) is None
    assert audits[0]["kind"] == "tool_post_merge_failed"


FILE_POST = {"ts": "1010.000100", "bot_id": SELF_BOT, "files": [{"id": "F1"}]}


@pytest.mark.parametrize("subtype", [None, "file_share", "thread_broadcast"])
@pytest.mark.parametrize("target_ts", [None, "1010.000100"])
def test_a_person_writing_after_the_file_post_gets_the_answer_as_a_new_reply(subtype, target_ts) -> None:
    follow_up = {"ts": "1020.000100", "user": "U_ASKER", "text": "합계도 알려줘", "subtype": subtype}
    m, updates, audits = _merger([PARENT, FILE_POST, follow_up])
    assert m.merge("C1", "1000.000001", 1005.0, "답", True, target_ts=target_ts) is None
    assert updates == []
    assert audits == []


@pytest.mark.parametrize(
    "later",
    [
        {"ts": "1008.000100", "user": "U_ASKER", "text": "파일 글보다 먼저 쓴 말"},
        {"ts": "1020.000100", "bot_id": "B_OTHER", "text": "다른 봇의 말"},
        {"ts": "1020.000100", "bot_id": SELF_BOT, "text": "작업 중"},
        {"ts": "1020.000100", "user": "U_ASKER", "subtype": "channel_join", "text": "참여"},
    ],
)
def test_nothing_from_a_person_after_the_file_post_keeps_the_merge(later) -> None:
    m, updates, _ = _merger([PARENT, FILE_POST, later])
    assert m.merge("C1", "1000.000001", 1005.0, "답", True) == "1010.000100"
    assert len(updates) == 1


def test_an_unreadable_thread_posts_the_answer_separately_even_with_a_known_target() -> None:
    m, updates, _ = _merger([], fail_read=True)
    assert m.merge("C1", "1000.000001", 1005.0, "답", True, target_ts="1010.000100") is None
    assert updates == []


def test_file_message_is_found_in_a_thread_longer_than_one_read() -> None:
    since = 1700000300.1234567
    thread: list[dict[str, Any]] = [
        {"ts": f"{1700000000 + i}.000100", "user": "U_ASKER", "text": f"말 {i}"} for i in range(249)
    ]
    thread.append({"ts": "1700000305.000100", "bot_id": SELF_BOT, "files": [{"id": "F1"}]})
    merger = SlackToolPostMerger(
        ThreadRepliesClient(thread), is_self=lambda msg: msg.get("bot_id") == SELF_BOT,
        update=lambda *_: None,
    )
    assert merger.find("C1", thread[0]["ts"], since) == "1700000305.000100"
