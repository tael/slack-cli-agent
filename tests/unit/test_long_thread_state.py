"""An unaddressed reply in a thread longer than one page is judged by the thread's latest replies."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from identity_support import fake_identity
from slack_replies_support import ThreadRepliesClient

from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.listener import EventListener

ROOT_TS = "1700000000.000000"
REPLY_COUNT = 60


def _ts(index: int) -> str:
    return f"{1700000000 + index}.000000"


def _long_thread(special: dict[int, dict[str, Any]]) -> ThreadRepliesClient:
    """A root (index 0) and REPLY_COUNT replies; `special` replaces the filler at an index."""
    return ThreadRepliesClient([
        {"user": "U1", "text": f"진행 상황 {index}", **special.get(index, {}), "ts": _ts(index)}
        for index in range(REPLY_COUNT + 1)
    ])


def _by_self(text: str) -> dict[str, Any]:
    return {"user": "U_BOT", "bot_id": "B_BOT", "text": text}


def _listener(client: ThreadRepliesClient, tmp_path: Path) -> EventListener:
    path = tmp_path / "channels.json"
    path.write_text(json.dumps({"C1": {"answer_unaddressed": True}}), encoding="utf-8")
    return EventListener(
        client, ChannelRegistry(path), ResponseGate(),
        identity=fake_identity(user_id="U0BOT"), is_bot=lambda uid: uid == "U0PEER",
    )


def _follow_up(text: str) -> dict[str, Any]:
    return {"channel": "C1", "user": "U1", "ts": _ts(REPLY_COUNT + 1), "thread_ts": ROOT_TS, "text": text}


def test_a_late_first_answer_counts_as_joined_and_overrides_an_early_peer_address(tmp_path: Path) -> None:
    client = _long_thread({
        1: {"text": "<@U0PEER> 검토해줘"},
        55: {"text": "<@U0BOT> 이어서 봐줘"},
        56: _by_self("확인했습니다."),
    })

    assert _listener(client, tmp_path).from_message(_follow_up("그거 어떻게 됐어?")) is not None
    assert len(client.replies_calls) == 1


def test_a_late_peer_address_overrides_an_early_exchange_with_this_bot(tmp_path: Path) -> None:
    client = _long_thread({
        1: {"text": "<@U0BOT> 검토해줘"},
        2: _by_self("확인했습니다."),
        55: {"text": "<@U0PEER> 이어서 봐줘"},
    })

    assert _listener(client, tmp_path).from_message(_follow_up("그거 어떻게 됐어?")) is None


def test_the_last_question_is_read_from_the_latest_replies(tmp_path: Path) -> None:
    asked = _long_thread({2: _by_self("확인했습니다."), 58: _by_self("지금 반영할까요?")})
    answered = _long_thread({2: _by_self("지금 반영할까요?"), 58: _by_self("반영했습니다.")})

    assert _listener(asked, tmp_path).from_message(_follow_up("네")) is not None
    assert _listener(answered, tmp_path).from_message(_follow_up("네")) is None


def test_a_thread_this_bot_opened_is_known_from_its_root(tmp_path: Path) -> None:
    client = _long_thread({0: _by_self("오늘 보고입니다.")})
    listener = _listener(client, tmp_path)

    joined, _asked, _peer_talk, root_self = listener._thread_state("C1", ROOT_TS)

    assert (joined, root_self) == (True, True)
