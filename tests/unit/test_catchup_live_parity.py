"""A request recovered by catch-up must be judged like the one the socket would have built.

Silence, auto-resume and tool permissions all read the request's bot fields, so a
difference here changes how the same message is treated after an outage.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields
from typing import Any

from identity_support import fake_identity

from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.context import VIA_APP_KEY, RequestContext
from slack_cli_agent.observability.notices import NoticeCatalog
from slack_cli_agent.reliability.catchup import CatchupService
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.listener import EventListener

OWNER = "UOWNER"

PEER = {
    "channel": "C1", "ts": "99000.0", "bot_id": "B_PEER", "user": "UPEERBOT",
    "subtype": "bot_message", "text": "<@U_BOT> 이 표 검토해 주세요",
    "attachments": [{"from_url": "https://example.invalid/a", "text": "미리보기"}],
}
HUMAN = {"channel": "C1", "ts": "99000.0", "user": "U1", "text": "<@U_BOT> 어제 건수"}
OWNER_VIA_APP = {
    "channel": "C1", "ts": "99000.0", "user": OWNER, "bot_id": "B_APP", "app_id": "A1",
    "text": "<@U_BOT> 어제 건수",
}


class _History:
    def __init__(self, messages: list[Mapping[str, Any]], replies: list[Mapping[str, Any]] | None = None) -> None:
        self._messages = messages
        self._replies = replies or []

    def read_history(self, channel, oldest, limit):
        return self._messages

    def read_thread(self, channel, thread_ts, limit, oldest=None):
        return self._replies

    def read_full_thread(self, channel, thread_ts, page_size):
        return self._replies


def _recovered(history: _History, channel: str = "C1") -> list[RequestContext]:
    service = CatchupService(
        history=history,
        gate=ResponseGate(),
        notices=NoticeCatalog(),
        settings=RuntimeSettings(),
        identity=fake_identity(user_id="U_BOT", bot_id="B_BOT"),
        now=lambda: 100_000.0,
        started_at=0.0,
        owner_user_id=OWNER,
    )
    return service.find_missed(channel, 3600).value()


def _live(event: Mapping[str, Any], tmp_path) -> RequestContext:
    listener = EventListener(
        client=None,
        channel_registry=ChannelRegistry(tmp_path / "channels.json"),
        gate=ResponseGate(),
        identity=fake_identity(user_id="U_BOT", bot_id="B_BOT"),
        owner_user_id=OWNER,
    )
    context = listener.from_app_mention(event)
    assert context is not None
    return context


def _differences(event: Mapping[str, Any], tmp_path) -> dict[str, tuple[Any, Any]]:
    live = _live(event, tmp_path)
    [recovered] = _recovered(_History([event]))
    return {
        f.name: (getattr(live, f.name), getattr(recovered, f.name))
        for f in fields(RequestContext)
        if getattr(live, f.name) != getattr(recovered, f.name)
    }


def _intended(event: Mapping[str, Any], *, via_app: bool = False) -> dict[str, tuple[Any, Any]]:
    """Where the two paths differ on purpose, as (live, recovered).

    text: ingress strips the self mention from a live request after the listener; catch-up
    bypasses ingress, so it strips it here.
    extra: for the same reason catch-up writes ingress's raw_text itself, plus the bot_id
    its bot-to-bot cap counts.
    """
    body = str(event["text"])
    base = {VIA_APP_KEY: True} if via_app else {}
    extra = {**base, "raw_text": body}
    if event.get("bot_id") and not via_app:
        extra["bot_id"] = event["bot_id"]
    return {"text": (body, body.replace("<@U_BOT>", "").strip()), "extra": (base, extra)}


def test_a_recovered_bot_request_is_marked_as_from_a_bot(tmp_path) -> None:
    [recovered] = _recovered(_History([PEER]))

    assert recovered.from_bot is True
    assert _differences(PEER, tmp_path) == _intended(PEER)


def test_a_recovered_human_request_is_not_marked_as_from_a_bot(tmp_path) -> None:
    [recovered] = _recovered(_History([HUMAN]))

    assert recovered.from_bot is False
    assert _differences(HUMAN, tmp_path) == _intended(HUMAN)


def test_the_owners_post_through_an_app_stays_the_owners_own_request(tmp_path) -> None:
    [recovered] = _recovered(_History([OWNER_VIA_APP]))

    assert (recovered.from_bot, recovered.bot_id) == (False, "")
    assert _differences(OWNER_VIA_APP, tmp_path) == _intended(OWNER_VIA_APP, via_app=True)


def test_a_recovered_direct_message_is_marked_as_one() -> None:
    event = {**HUMAN, "channel": "D1", "channel_type": "im"}

    [recovered] = _recovered(_History([event]), channel="D1")

    assert recovered.is_direct_message is True


def test_the_owners_unnamed_follow_up_through_an_app_is_recovered() -> None:
    thread: list[Mapping[str, Any]] = [
        {"ts": "97000.0", "user": OWNER, "text": "<@U_BOT> 처음", "reactions": [{"name": "white_check_mark"}]},
        {"ts": "97500.0", "bot_id": "B_BOT", "user": "U_BOT", "text": "답했습니다"},
        {"ts": "99000.0", "bot_id": "B_APP", "user": OWNER, "text": "그럼 원인은 무엇인가요?"},
    ]

    [recovered] = _recovered(_History([{**thread[0], "reply_count": 2}], thread))

    assert (recovered.ts, recovered.from_bot, recovered.unaddressed) == ("99000.0", False, True)
