"""Observe-only channels: no turn, and only allowed senders reach the event log."""

from __future__ import annotations

import json
from typing import cast

import pytest
from identity_support import UserIdIdentity

from slack_cli_agent.config.channel import ChannelConfig, ChannelRegistry
from slack_cli_agent.slack.listener import EventListener
from slack_cli_agent.slack.observe_log import ObserveLog

BUS = "CBUS"
OWNER = "UOWNER"


class _Channels:
    def __init__(self, configs):
        self._configs = configs

    def get(self, channel_id):
        return self._configs.get(channel_id)


def _listener(configs, bus_dir=None):
    obj = EventListener.__new__(EventListener)
    obj._owner_user_id = OWNER
    obj._identity = UserIdIdentity("UBOT")
    obj._channels = cast(ChannelRegistry, _Channels(configs))
    obj._observe_log = ObserveLog()
    obj._bus_dir = bus_dir
    obj._bus_dir_warned = False
    return obj


def _bus(tmp_path, **extra):
    data = {"observe_only": True, "event_log": str(tmp_path / "bus.jsonl"), **extra}
    return {BUS: ChannelConfig.from_dict(BUS, data)}


def _rows(tmp_path):
    path = tmp_path / "bus.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def _event(**kw):
    return {"channel": BUS, "ts": "1.1", "text": "hi", "user": "UPEER", **kw}


def test_config_defaults_and_parsing():
    cfg = ChannelConfig.from_dict("C1", {})
    assert cfg.observe_only is False and cfg.allowed_senders == frozenset() and cfg.event_log == ""
    cfg = ChannelConfig.from_dict("C1", {"observe_only": True, "allowed_senders": ["U1", "B2"], "event_log": "/x"})
    assert cfg.observe_only and cfg.allowed_senders == {"U1", "B2"} and cfg.event_log == "/x"
    assert "observe_only" not in cfg.extra


def test_config_bad_values_read_strict():
    cfg = ChannelConfig.from_dict("C1", {"observe_only": "false", "allowed_senders": "U1"})
    assert cfg.observe_only is True
    assert cfg.allowed_senders == frozenset()


@pytest.mark.parametrize(
    "event",
    [
        _event(text="<@UBOT> hi"),
        _event(),
        _event(thread_ts="0.5"),
        _event(user="", bot_id="B9"),
    ],
)
def test_observe_channel_builds_no_turn(tmp_path, event):
    listener = _listener(_bus(tmp_path, allowed_senders=["UPEER", "B9"]))
    assert listener.from_message(event) is None
    assert listener.from_app_mention(event) is None


def test_allowed_user_and_bot_are_appended(tmp_path):
    listener = _listener(_bus(tmp_path, allowed_senders=["UPEER", "B9"]))
    listener.from_message(_event(thread_ts="0.5"))
    listener.from_message(_event(ts="2.2", user="", bot_id="B9", text="from bot"))
    rows = _rows(tmp_path)
    assert [r["ts"] for r in rows] == ["1.1", "2.2"]
    assert rows[0]["thread_ts"] == "0.5" and rows[0]["channel"] == BUS and rows[0]["received_at"]
    assert rows[1]["bot_id"] == "B9" and rows[1]["text"] == "from bot"
    assert set(rows[0]) == {"ts", "thread_ts", "channel", "user", "bot_id", "text", "received_at"}


def test_unlisted_sender_is_dropped_and_owner_allowed(tmp_path):
    listener = _listener(_bus(tmp_path, allowed_senders=["UOTHER"]))
    listener.from_message(_event())
    listener.from_message(_event(ts="3.3", user="", bot_id="B7"))
    assert _rows(tmp_path) == []
    listener.from_message(_event(ts="4.4", user=OWNER))
    assert [r["ts"] for r in _rows(tmp_path)] == ["4.4"]


def test_mention_seen_on_both_paths_is_logged_once(tmp_path):
    listener = _listener(_bus(tmp_path, allowed_senders=["UPEER"]))
    listener.from_app_mention(_event())
    listener.from_message(_event())
    assert len(_rows(tmp_path)) == 1


def test_write_failure_does_not_raise(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    cfg = ChannelConfig.from_dict(
        BUS, {"observe_only": True, "allowed_senders": ["UPEER"], "event_log": str(blocker / "sub" / "l.jsonl")}
    )
    assert _listener({BUS: cfg}).from_message(_event()) is None


def test_default_log_path_under_bus_dir(tmp_path):
    cfg = ChannelConfig.from_dict(BUS, {"observe_only": True, "allowed_senders": ["UPEER"]})
    _listener({BUS: cfg}, bus_dir=tmp_path / "bus").from_message(_event())
    assert (tmp_path / "bus" / f"{BUS}.jsonl").exists()


def test_no_event_log_and_no_bus_dir_skips_with_one_warning(tmp_path, caplog):
    cfg = ChannelConfig.from_dict(BUS, {"observe_only": True, "allowed_senders": ["UPEER"]})
    listener = _listener({BUS: cfg})
    with caplog.at_level("WARNING"):
        assert listener.from_message(_event()) is None
        assert listener.from_message(_event(ts="2.2")) is None
    assert len([r for r in caplog.records if "기록하지 않는다" in r.message]) == 1
    assert list(tmp_path.iterdir()) == []


def test_normal_channel_is_untouched(tmp_path):
    listener = _listener({"C1": ChannelConfig.from_dict("C1", {})})
    assert listener._observed(_event(channel="C1")) is False
    assert listener._observed(_event(channel="CUNKNOWN")) is False
    assert not (tmp_path / "bus.jsonl").exists()


def test_catchup_channel_list_skips_observe_only(tmp_path):
    from slack_cli_agent.core.application import Application

    path = tmp_path / "channels.json"
    path.write_text(json.dumps({"C1": {}, BUS: {"observe_only": True}}))
    app = Application.__new__(Application)
    app._channels = ChannelRegistry(path)
    assert app.channel_ids() == ["C1"]
