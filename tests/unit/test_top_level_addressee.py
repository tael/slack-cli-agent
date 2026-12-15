"""A top-level post opening with a person's mention belongs to that person.

The owner's post included: `<@person> ...` is addressed to the person, so
this bot leaves it alone. A mention inside the sentence only refers to
someone and the post stays this bot's.
"""

from __future__ import annotations

from pathlib import Path

from identity_support import fake_identity
from test_slack import FakeWebClient

from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.listener import EventListener


def _listener(tmp_path: Path) -> EventListener:
    channels_file = tmp_path / "channels.json"
    channels_file.write_text('{"C1": {"answer_top_level": true}}', encoding="utf-8")
    return EventListener(
        FakeWebClient(), ChannelRegistry(channels_file), ResponseGate(), identity=fake_identity(),
    )


def test_top_post_opening_with_person_mention_left_to_that_person(tmp_path: Path) -> None:
    event = {"channel": "C1", "user": "U1", "ts": "2.0",
             "text": "<@UPERSON> 수봉봇을 안전하게 제거하겠습니다."}
    assert _listener(tmp_path).from_message(event) is None


def test_top_post_naming_person_mid_sentence_still_answered(tmp_path: Path) -> None:
    event = {"channel": "C1", "user": "U1", "ts": "2.0",
             "text": "이 내용 <@UPERSON> 님께 보낼 문안으로 정리해"}
    ctx = _listener(tmp_path).from_message(event)
    assert ctx is not None
    assert ctx.unaddressed is True
