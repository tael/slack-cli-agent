"""The owner's message sent through a connected app is the owner's, not a bot's."""

from __future__ import annotations

from slack_cli_agent.slack.listener import EventListener


class _Identity:
    known = True

    def is_self(self, msg):
        return msg.get("user") == "UBOT"

    def is_mentioned(self, text):
        return False


def _listener(owner):
    obj = EventListener.__new__(EventListener)
    obj._owner_user_id = owner
    obj._identity = _Identity()
    return obj


EVENT = {"bot_id": "B1", "app_id": "A1", "user": "UOWNER", "text": "hi", "channel": "C1"}


def test_owner_via_app_loses_bot_markers():
    out = _listener("UOWNER")._owner_via_app(EVENT)
    assert "bot_id" not in out and out["user"] == "UOWNER"


def test_other_user_stays_a_bot():
    assert _listener("UOWNER")._owner_via_app({**EVENT, "user": "UOTHER"}) is not None
    assert "bot_id" in _listener("UOWNER")._owner_via_app({**EVENT, "user": "UOTHER"})


def test_self_post_stays_a_bot():
    assert "bot_id" in _listener("UBOT")._owner_via_app({**EVENT, "user": "UBOT"})


def test_no_owner_configured_changes_nothing():
    assert "bot_id" in _listener("")._owner_via_app(EVENT)
