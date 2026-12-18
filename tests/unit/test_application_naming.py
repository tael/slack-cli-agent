"""The user-name resolver is actually wired into assembly.

UserNamer unit tests all pass even when it is never wired in, and then one bot shows up
under two names in the same transcript.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from application_support import transcript_builder

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.application import Application
from slack_cli_agent.slack.names import UserNamer

BOT_USER_ID = "U_BOT"


class fake_client:
    """auth_test returns the bot's own id, users_info a different name: the two paths must differ."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def auth_test(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("auth_test")
        return {"ok": True, "user_id": BOT_USER_ID}

    def users_info(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("users_info")
        return {"ok": True, "user": {"profile": {"real_name": "Shinji Ikari Bot"}}}

    def __getattr__(self, name: str) -> Any:
        def call(**kwargs: Any) -> dict[str, Any]:
            self.calls.append(name)
            return {"ok": True}

        return call


@pytest.fixture
def client() -> fake_client:
    return fake_client()


@pytest.fixture
def app(tmp_path: Path, client: fake_client) -> Application:
    binary = tmp_path / "bin" / "fake-engine"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    profile = Profile.from_dict({
        "name": "testbot",
        "display_name": "신지",
        "primary_engine": {"type": "claude", "binary": str(binary), "model": "model-a"},
        "state_dir": str(tmp_path / "state"),
        "owner_user_id": "U_OWNER",
    })
    return Application(profile, client)


class TestNameVerdictInjection:
    def test_the_verdict_is_user_namer(self, app: Application) -> None:
        assert isinstance(app.user_namer(), UserNamer)

    def test_returns_the_same_verdict_object(self, app: Application) -> None:
        assert app.user_namer() is app.user_namer()

    def test_bot_itself_appears_as_profile_display_name(self, app: Application) -> None:
        verdict = app.user_namer()
        assert verdict.name_of(BOT_USER_ID) == "신지"
        assert verdict.name_of("U_SOMEONE") == "Shinji Ikari Bot"

    def test_assembly_alone_does_not_call_slack(
        self, app: Application, client: fake_client
    ) -> None:
        app.user_namer()
        assert client.calls == []

    def test_transcript_participants_and_this_turn_body_use_the_same_verdict(self, app: Application) -> None:
        verdict = app.user_namer()
        assert app._transcript_builder()._called._name is verdict
        assert app._transcript_builder()._speaker._name_resolver is verdict
        assert app._late_addendum()._called._name is verdict
        assert app._participants()._name_resolver is verdict
        assert transcript_builder(app)._called._name is verdict
