from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent import supervise_cli
from slack_cli_agent.config.profile import Profile


class _Resolver:
    def bot_token(self) -> str:
        return "xoxb-test"


def _profile(tmp_path: Path, **overrides: Any) -> Profile:
    data: dict[str, Any] = {
        "name": "testbot",
        "display_name": "시험봇",
        "primary_engine": {"type": "claude", "binary": "/bin/sh", "model": "m"},
        "state_dir": str(tmp_path / "state"),
        "owner_user_id": "U_OWNER",
        "owner_dm": "D_OWNER",
        "troubleshoot_channel": "C_ADMIN",
    }
    data.update(overrides)
    return Profile.from_dict(data)


class _Sent(list[str]):
    def __init__(self) -> None:
        super().__init__()
        self.fail: set[str] = set()
        self.tried: list[str] = []


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> _Sent:
    sent = _Sent()
    fail = sent.fail
    tried = sent.tried

    class _Client:
        def __init__(self, token: str) -> None:
            pass

        def chat_postMessage(self, channel: str, text: str) -> None:
            tried.append(channel)
            if channel in fail:
                raise RuntimeError("not_in_channel")
            sent.append(channel)

    monkeypatch.setattr(supervise_cli, "web_client", _Client)
    monkeypatch.setattr(supervise_cli, "resolver_for", lambda profile: _Resolver())
    return sent


def test_sends_to_admin_channel(tmp_path: Path, posted: _Sent) -> None:
    supervise_cli._admin_sender(_profile(tmp_path))("재기동 완료")
    assert posted == ["C_ADMIN"]


def test_empty_admin_channel_falls_back_to_owner_dm(tmp_path: Path, posted: _Sent) -> None:
    supervise_cli._admin_sender(_profile(tmp_path, troubleshoot_channel=""))("재기동 완료")
    assert posted == ["D_OWNER"]


def test_admin_send_failure_falls_back_to_owner_dm(tmp_path: Path, posted: _Sent) -> None:
    posted.fail.add("C_ADMIN")
    supervise_cli._admin_sender(_profile(tmp_path))("재기동 완료")
    assert posted == ["D_OWNER"]


def test_audit_channel_comes_first(tmp_path: Path, posted: _Sent) -> None:
    supervise_cli._admin_sender(_profile(tmp_path, audit_channel="C_AUDIT"))("재기동 완료")
    assert posted == ["C_AUDIT"]
    assert posted.tried == ["C_AUDIT"]


def test_audit_send_failure_falls_back_to_admin(tmp_path: Path, posted: _Sent) -> None:
    posted.fail.add("C_AUDIT")
    supervise_cli._admin_sender(_profile(tmp_path, audit_channel="C_AUDIT"))("재기동 완료")
    assert posted == ["C_ADMIN"]


def test_both_channels_failing_falls_back_to_owner_dm(tmp_path: Path, posted: _Sent) -> None:
    posted.fail.update({"C_AUDIT", "C_ADMIN"})
    supervise_cli._admin_sender(_profile(tmp_path, audit_channel="C_AUDIT"))("재기동 완료")
    assert posted == ["D_OWNER"]
    assert posted.tried == ["C_AUDIT", "C_ADMIN", "D_OWNER"]


def test_same_channel_is_tried_once(tmp_path: Path, posted: _Sent) -> None:
    posted.fail.add("C_ADMIN")
    supervise_cli._admin_sender(_profile(tmp_path, audit_channel="C_ADMIN"))("재기동 완료")
    assert posted.tried == ["C_ADMIN", "D_OWNER"]


def test_audit_channel_is_optional_and_parsed(tmp_path: Path) -> None:
    empty = _profile(tmp_path)
    assert empty.audit_channel == ""
    assert not any("audit_channel" in problem for problem in empty.validate())
    assert _profile(tmp_path, audit_channel="C_AUDIT").audit_channel == "C_AUDIT"
