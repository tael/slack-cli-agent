"""`reply_ratio` drops ordinary unaddressed messages and keeps the exempt ones."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from identity_support import fake_identity
from slack_replies_support import ThreadRepliesClient

from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.listener import EventListener

ROOT_TS = "1700000000.000000"
ORDINARY = {"channel": "C1", "user": "U1", "ts": "1700000009.000000", "text": "이거 왜 느려졌어?"}


def _listener(tmp_path: Path, rows: list[tuple[str, dict[str, Any]]], last_reply: str = "") -> EventListener:
    path = tmp_path / "channels.json"
    path.write_text(json.dumps({"C1": {"answer_unaddressed": True, "reply_ratio": 0}}), encoding="utf-8")
    client = ThreadRepliesClient([
        {"user": "U1", "text": "배포 상태 봐줘", "ts": ROOT_TS},
        {"user": "U_BOT", "bot_id": "B_BOT", "text": last_reply, "ts": "1700000001.000000"},
    ])
    return EventListener(
        client, ChannelRegistry(path), ResponseGate(), identity=fake_identity(),
        audit=lambda kind, **fields: rows.append((kind, fields)), owner_user_id="UOWNER",
    )


@pytest.mark.parametrize("thread", [{}, {"thread_ts": ROOT_TS}], ids=["top_level", "thread_reply"])
def test_an_ordinary_message_is_dropped_and_recorded(tmp_path: Path, thread: dict[str, Any]) -> None:
    rows: list[tuple[str, dict[str, Any]]] = []

    assert _listener(tmp_path, rows, "확인했습니다.").from_message({**ORDINARY, **thread}) is None
    assert [(kind, fields["message_ts"]) for kind, fields in rows] == [("ratio_skipped", ORDINARY["ts"])]


@pytest.mark.parametrize(
    "change",
    [{"user": "UOWNER"}, {"files": [{"id": "F1"}]}, {"thread_ts": ROOT_TS, "text": "네"}],
    ids=["owner_post", "attachment", "reply_to_the_bots_question"],
)
def test_an_exempt_message_is_kept(tmp_path: Path, change: dict[str, Any]) -> None:
    rows: list[tuple[str, dict[str, Any]]] = []

    context = _listener(tmp_path, rows, "지금 반영할까요?").from_message({**ORDINARY, **change})

    assert context is not None
    assert context.unaddressed is True
    assert rows == []
