"""The Airflow note and the peer revival note come from bundled plugins the
profile opts into, not from the core section list."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, ClassVar

import pytest

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.application import Application
from slack_cli_agent.plugin.airflow import AirflowSection
from slack_cli_agent.plugin.base import BotPlugin
from slack_cli_agent.plugin.loader import PluginLoader, PluginLoadError
from slack_cli_agent.plugin.peer import PeerRecoverySection
from slack_cli_agent.prompt.sections import CompositionContext
from tests.unit.test_application import FakeSlackClient

_PEER = {
    "name": "mametchi", "display_name": "마메치",
    "state_dir": "/home/op/.mametchi", "work_root": "/home/op/.mametchi/work",
    "launch_label": "local.mametchi",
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
    def test_플러그인_없이는_두_섹션이_없다(self, tmp_path: Path) -> None:
        app = Application(_profile(tmp_path), FakeSlackClient())
        kinds = _kinds(app)
        assert AirflowSection not in kinds
        assert PeerRecoverySection not in kinds

    def test_동봉_플러그인을_적으면_두_섹션이_실린다(self, tmp_path: Path) -> None:
        app = Application(_profile(tmp_path, plugins=_BUNDLED), FakeSlackClient())
        kinds = _kinds(app)
        assert AirflowSection in kinds
        assert PeerRecoverySection in kinds

    def test_짝_봇_안내가_프로필의_짝_봇으로_조립된다(self, tmp_path: Path) -> None:
        app = Application(_profile(tmp_path, plugins=_BUNDLED), FakeSlackClient())
        owner = Principal(
            user_id="U_OWNER", channel="D1", trust=TrustLevel.OWNER, is_direct_message=True,
        )
        text = app._composer().compose(CompositionContext(principal=owner))
        assert "짝 봇 마메치" in text
        assert "local.mametchi.worker" in text

    @pytest.mark.parametrize(("field", "plugin"), [
        ("airflow_ctl", "slack_cli_agent.plugin.airflow"),
        ("peer", "slack_cli_agent.plugin.peer"),
    ])
    def test_설정만_있고_플러그인이_없으면_경고한다(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, field: str, plugin: str,
    ) -> None:
        others = [p for p in _BUNDLED if p != plugin]
        with caplog.at_level(logging.WARNING):
            Application(_profile(tmp_path, plugins=others), FakeSlackClient())
        assert any(plugin in r.getMessage() and field in r.getMessage() for r in caplog.records)

    def test_설정도_플러그인도_없으면_경고하지_않는다(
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
    def test_takes_profile_플러그인은_프로필을_받는다(self, tmp_path: Path) -> None:
        profile = _profile(tmp_path)
        result = PluginLoader().load([f"{__name__}:_NeedsProfile"], profile=profile)
        assert result.ok
        plugin = result.plugins[0]
        assert isinstance(plugin, _NeedsProfile)
        assert plugin.profile is profile

    def test_프로필_없이_부르면_적재_실패다(self) -> None:
        with pytest.raises(PluginLoadError):
            PluginLoader(strict=True).load([f"{__name__}:_NeedsProfile"])


class TestAirflowNoteCheck:
    def test_안내_파일이_없으면_경고한다(self, tmp_path: Path) -> None:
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

    def test_기동_점검이_플러그인_점검을_돌린다(self, tmp_path: Path) -> None:
        from slack_cli_agent.preflight.suite import PreflightSuite

        profile = _profile(tmp_path, plugins=["slack_cli_agent.plugin.airflow"])
        report = PreflightSuite().run(profile)
        assert any("airflow_note.md" in r.detail for r in report.results)
