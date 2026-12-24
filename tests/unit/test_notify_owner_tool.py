from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[2] / "tools" / "notify-owner.py"


@pytest.fixture
def tool(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("notify_owner_tool", TOOL)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "default_profile_write_dir", lambda: tmp_path)
    monkeypatch.setattr(mod, "read_bot_token", lambda _p: "xoxb-test")
    return mod


def _profile(tmp_path, **extra):
    (tmp_path / "bot.json").write_text(json.dumps({"owner_user_id": "U1", **extra}), encoding="utf-8")


def _fake(tool, monkeypatch, replies):
    calls = []

    def call(method, data, token):
        calls.append((method, dict(data)))
        reply = replies[len(calls) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(tool, "call", call)
    return calls


def test_posts_to_admin_channel_when_set(tool, tmp_path, monkeypatch):
    _profile(tmp_path, troubleshoot_channel="C9")
    calls = _fake(tool, monkeypatch, [{"ok": True}])
    tool.main(["x", "bot", "hi"])
    assert calls == [("chat.postMessage", {"channel": "C9", "text": "hi"})]


def test_falls_back_to_dm_when_unset(tool, tmp_path, monkeypatch):
    _profile(tmp_path)
    calls = _fake(tool, monkeypatch, [{"ok": True, "channel": {"id": "D1"}}, {"ok": True}])
    tool.main(["x", "bot", "hi"])
    assert calls == [
        ("conversations.open", {"users": "U1"}),
        ("chat.postMessage", {"channel": "D1", "text": "hi"}),
    ]


@pytest.mark.parametrize("failure", [{"ok": False, "error": "not_in_channel"}, OSError("down")])
def test_falls_back_to_dm_when_admin_post_fails(tool, tmp_path, monkeypatch, failure):
    _profile(tmp_path, troubleshoot_channel="C9")
    calls = _fake(
        tool, monkeypatch, [failure, {"ok": True, "channel": {"id": "D1"}}, {"ok": True}]
    )
    tool.main(["x", "bot", "hi"])
    assert [c[0] for c in calls] == ["chat.postMessage", "conversations.open", "chat.postMessage"]
    assert calls[-1][1]["channel"] == "D1"


def test_dm_option_skips_admin_channel(tool, tmp_path, monkeypatch):
    _profile(tmp_path, troubleshoot_channel="C9")
    calls = _fake(tool, monkeypatch, [{"ok": True, "channel": {"id": "D1"}}, {"ok": True}])
    tool.main(["x", "--dm", "bot", "hi"])
    assert [c[0] for c in calls] == ["conversations.open", "chat.postMessage"]


def _channels(tmp_path, monkeypatch, mapping):
    (tmp_path / ".bot").mkdir()
    (tmp_path / ".bot" / "channels.json").write_text(json.dumps(mapping), encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)


def test_channel_option_posts_only_to_the_named_channel(tool, tmp_path, monkeypatch):
    _channels(tmp_path, monkeypatch, {"C7": {"name": "board"}})
    calls = _fake(tool, monkeypatch, [{"ok": True}])
    tool.main(["x", "--channel", "board", "bot", "hi"])
    assert calls == [("chat.postMessage", {"channel": "C7", "text": "hi", "unfurl_links": "false"})]


@pytest.mark.parametrize("mapping", [{"C7": {"name": "board"}}, {}])
def test_channel_option_fails_without_falling_back(tool, tmp_path, monkeypatch, mapping):
    _channels(tmp_path, monkeypatch, mapping)
    calls = _fake(tool, monkeypatch, [{"ok": False, "error": "not_in_channel"}])
    with pytest.raises(SystemExit) as caught:
        tool.main(["x", "--channel", "board", "bot", "hi"])
    assert caught.value.code not in (0, None)
    assert [c[0] for c in calls] == ["chat.postMessage"] * len(mapping)
