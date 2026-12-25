"""The owner's message sent through a connected app is the owner's, not a bot's."""

from __future__ import annotations

from typing import Any

from identity_support import UserIdIdentity

from slack_cli_agent.core.pipeline_record import _origin_fields
from slack_cli_agent.slack.listener import EventListener


def _listener(owner):
    obj = EventListener.__new__(EventListener)
    obj._owner_user_id = owner
    obj._identity = UserIdIdentity("UBOT")
    return obj


EVENT = {"bot_id": "B1", "app_id": "A1", "user": "UOWNER", "text": "hi", "channel": "C1"}


def test_owner_via_app_loses_bot_markers():
    out = _listener("UOWNER")._owner_via_app(EVENT)
    assert "bot_id" not in out and out["user"] == "UOWNER"


def test_owner_via_app_request_row_keeps_how_it_was_posted():
    listener = _listener("UOWNER")
    context = listener._context_from_event(listener._owner_via_app(EVENT), unaddressed=False, is_dm=False)
    assert _origin_fields(context) == {"from_bot": False, "via_app": True, "synthetic": False}


def test_typed_request_row_is_not_via_app():
    typed = {"user": "UOWNER", "text": "hi", "channel": "C1"}
    context = _listener("UOWNER")._context_from_event(typed, unaddressed=False, is_dm=False)
    assert _origin_fields(context)["via_app"] is False


def test_other_user_stays_a_bot():
    assert _listener("UOWNER")._owner_via_app({**EVENT, "user": "UOTHER"}) is not None
    assert "bot_id" in _listener("UOWNER")._owner_via_app({**EVENT, "user": "UOTHER"})


def test_self_post_stays_a_bot():
    assert "bot_id" in _listener("UBOT")._owner_via_app({**EVENT, "user": "UBOT"})


def test_no_owner_configured_changes_nothing():
    assert "bot_id" in _listener("")._owner_via_app(EVENT)


class _Limiter:
    def __init__(self):
        self.calls = []

    def allowed(self, *args, **kwargs):
        self.calls.append("allowed")
        return False

    def reset(self, key):
        self.calls.append("reset")


def test_app_mention_from_owner_via_app_skips_peer_rules():
    obj = _listener("UOWNER")
    limiter = _Limiter()
    seen: list = []
    stub: Any = obj  # mypy rejects method assignment, so view it as Any
    stub._observed = lambda event: False
    stub._peer_limiter = limiter

    def context(event, **kw):
        seen.append(event)
        return "ctx"

    stub._context_from_event = context

    assert obj.from_app_mention(EVENT) == "ctx"
    assert limiter.calls == ["reset"]
    assert "bot_id" not in seen[0]
