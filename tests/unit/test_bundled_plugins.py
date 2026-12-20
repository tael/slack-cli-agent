"""The Airflow note and the peer revival note come from bundled plugins the
profile opts into, not from the core section list."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, ClassVar

import pytest
from test_application import FakeSlackClient

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.application import Application
from slack_cli_agent.plugin.airflow import AirflowSection
from slack_cli_agent.plugin.base import BotPlugin
from slack_cli_agent.plugin.loader import PluginLoader, PluginLoadError
from slack_cli_agent.plugin.peer import PeerRecoverySection
from slack_cli_agent.prompt.sections import CompositionContext

_PEER = {
    "name": "examplebot", "display_name": "마메치",
    "state_dir": "/home/example/.examplebot", "work_root": "/home/example/.examplebot/work",
    "launch_label": "local.examplebot",
}
_BUNDLED = ["slack_cli_agent.plugin.airflow", "slack_cli_agent.plugin.peer"]


def _profile(tmp_path: Path, **overrides: Any) -> Profile:
    binary = tmp_path / "bin" / "fake-engine"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    data: dict[str, Any] = {
        "name": "testbot",
        "primary_engine": {"type": "claude", "binary": str(binary), "model": "model-a"},
        "state_dir": str(tmp_path / "state"),
        "owner_user_id": "U_OWNER",
        "troubleshoot_channel": "C_TROUBLE",
        "airflow_ctl": "/opt/airflow_ctl.sh",
        "peer": _PEER,
    }
    data.update(overrides)
    return Profile.from_dict(data)


def _kinds(app: Application) -> list[type]:
    return [type(s) for s in app._prompt_sections()]


class TestCoreSectionList:
    def test_without_a_plugin_the_two_sections_are_absent(self, tmp_path: Path) -> None:
        app = Application(_profile(tmp_path), FakeSlackClient())
        kinds = _kinds(app)
        assert AirflowSection not in kinds
        assert PeerRecoverySection not in kinds

    def test_listing_a_bundled_plugin_loads_two_sections(self, tmp_path: Path) -> None:
        app = Application(_profile(tmp_path, plugins=_BUNDLED), FakeSlackClient())
        kinds = _kinds(app)
        assert AirflowSection in kinds
        assert PeerRecoverySection in kinds

    def test_the_partner_bot_guidance_is_assembled_from_the_profiles_partner_bot(self, tmp_path: Path) -> None:
        app = Application(_profile(tmp_path, plugins=_BUNDLED), FakeSlackClient())
        owner = Principal(
            user_id="U_OWNER", channel="D1", trust=TrustLevel.OWNER, is_direct_message=True,
        )
        text = app._composer().compose(CompositionContext(principal=owner))
        assert "짝 봇 마메치" in text
        assert "local.examplebot.worker" in text

    @pytest.mark.parametrize(("field", "plugin"), [
        ("airflow_ctl", "slack_cli_agent.plugin.airflow"),
        ("peer", "slack_cli_agent.plugin.peer"),
    ])
    def test_warns_when_only_config_exists_without_plugin(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, field: str, plugin: str,
    ) -> None:
        others = [p for p in _BUNDLED if p != plugin]
        with caplog.at_level(logging.WARNING):
            Application(_profile(tmp_path, plugins=others), FakeSlackClient())
        assert any(plugin in r.getMessage() and field in r.getMessage() for r in caplog.records)

    def test_no_warning_when_neither_config_nor_plugin(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.WARNING):
            Application(_profile(tmp_path, airflow_ctl=None, peer=None), FakeSlackClient())
        assert not any("slack_cli_agent.plugin." in r.getMessage() for r in caplog.records)


class _NeedsProfile(BotPlugin):
    name = "needs-profile"
    takes_profile: ClassVar[bool] = True

    def __init__(self, profile: Profile) -> None:
        self.profile = profile



class TestLoaderPassesProfile:
    def test_takes_profile_plugin_receives_the_profile(self, tmp_path: Path) -> None:
        profile = _profile(tmp_path)
        result = PluginLoader().load([f"{__name__}:_NeedsProfile"], profile=profile)
        assert result.ok
        plugin = result.plugins[0]
        assert isinstance(plugin, _NeedsProfile)
        assert plugin.profile is profile

    def test_calling_without_a_profile_is_a_load_failure(self) -> None:
        with pytest.raises(PluginLoadError):
            PluginLoader(strict=True).load([f"{__name__}:_NeedsProfile"])


class TestAirflowNoteCheck:
    def test_missing_guidance_file_warns(self, tmp_path: Path) -> None:
        from slack_cli_agent.plugin.airflow import AirflowPlugin
        from slack_cli_agent.preflight.check import PreflightContext

        profile = _profile(tmp_path)
        (check,) = AirflowPlugin().preflight_checks()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False and result.fatal is False
        assert "airflow_note.md" in result.detail

        profile.paths.prompts.mkdir(parents=True, exist_ok=True)
        (profile.paths.prompts / "airflow_note.md").write_text("본문", encoding="utf-8")
        assert check.run(PreflightContext(profile=profile)).ok is True

    def test_startup_check_runs_plugin_check(self, tmp_path: Path) -> None:
        from slack_cli_agent.preflight.suite import PreflightSuite

        profile = _profile(tmp_path, plugins=["slack_cli_agent.plugin.airflow"])
        report = PreflightSuite().run(profile)
        assert any("airflow_note.md" in r.detail for r in report.results)
