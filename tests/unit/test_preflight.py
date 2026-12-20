"""Startup preflight: PreflightCheck, PreflightRunner, and the concrete checks."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from slack_cli_agent.config.profile import KNOWN_KEYS as PROFILE_KNOWN_KEYS
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy, GeminiEnvironmentPolicy
from slack_cli_agent.preflight.check import CheckResult, PreflightCheck, PreflightContext
from slack_cli_agent.preflight.checks import (
    AgentFileCheck,
    ChannelSettingsReadableCheck,
    EngineBinaryCheck,
    EngineHomeCredentialCheck,
    EngineSettingsCheck,
    McpCredentialCheck,
    McpServerCheck,
    OwnerSettingsInertCheck,
    ProfilePermissionCheck,
    ProfileUnknownKeysCheck,
    PromptFileCheck,
    ToolAllowlistEnforcementCheck,
    WorkdirCheck,
)
from slack_cli_agent.preflight.runner import PreflightRunner
from slack_cli_agent.preflight.suite import PreflightSuite


def make_profile(tmp_path: Path, **overrides) -> Profile:
    data = {
        "name": "example",
        "primary_engine": {"type": "claude", "binary": str(tmp_path / "claude_bin"), "model": "m"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "state_dir": str(tmp_path / "state"),
    }
    data.update(overrides)
    return Profile.from_dict(data)


def make_executable(path: Path) -> None:
    path.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class TestCheckResult:
    def test_default_is_fatal(self) -> None:
        result = CheckResult(ok=False, detail="문제")
        assert result.fatal is True

    def test_fatal_false_gives_warning_only(self) -> None:
        result = CheckResult(ok=False, detail="경고", fatal=False)
        assert result.fatal is False


class TestPreflightCheckContract:
    def test_abc_cannot_be_instantiated_directly(self) -> None:
        with pytest.raises(TypeError):
            PreflightCheck()  # type: ignore[abstract]




class TestPromptFileCheck:
    def test_passes_when_the_needed_name_is_absent(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        check = PromptFileCheck(required_names=[])
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_missing_file_fails(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        check = PromptFileCheck(required_names=["PERSONA"])
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "PERSONA" in result.detail
        assert result.fatal is True

    def test_blank_file_fails(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.prompts.mkdir(parents=True)
        (profile.paths.prompts / "persona.md").write_text("   ", encoding="utf-8")
        check = PromptFileCheck(required_names=["PERSONA"])
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "비어 있다" in result.detail

    def test_file_present_with_content_passes(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.prompts.mkdir(parents=True)
        (profile.paths.prompts / "persona.md").write_text("안녕", encoding="utf-8")
        check = PromptFileCheck(required_names=["PERSONA"])
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_a_required_name_served_by_the_package_default_passes(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = PromptFileCheck(required_names=["WELCOME"]).run(PreflightContext(profile=profile))
        assert result.ok is True, result.detail

    def test_a_blank_override_in_the_state_dir_warns_without_any_required_name(self, tmp_path: Path) -> None:
        # The library serves the state dir copy before the package default, so a
        # blank override fails the turn that reads it even though nobody listed it.
        profile = make_profile(tmp_path)
        profile.paths.prompts.mkdir(parents=True)
        (profile.paths.prompts / "welcome.md").write_text("\n", encoding="utf-8")
        result = PromptFileCheck(required_names=[]).run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is False
        assert "welcome" in result.detail

    def test_an_undecodable_override_is_reported_not_raised(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.prompts.mkdir(parents=True)
        (profile.paths.prompts / "welcome.md").write_bytes(b"\xff\xfe\xfd")
        result = PromptFileCheck(required_names=[]).run(PreflightContext(profile=profile))
        assert result.ok is False and result.fatal is False

    def test_resolve_falls_back_to_the_package_default_and_prefers_the_state_dir(self, tmp_path: Path) -> None:
        from slack_cli_agent.prompt.library import PACKAGE_DEFAULTS_DIR, PromptLibrary

        profile = make_profile(tmp_path)
        library = PromptLibrary(profile.paths.prompts)
        assert library.resolve("WELCOME") == PACKAGE_DEFAULTS_DIR / "welcome.md"
        profile.paths.prompts.mkdir(parents=True)
        (profile.paths.prompts / "welcome.md").write_text("x", encoding="utf-8")
        assert library.resolve("WELCOME") == profile.paths.prompts / "welcome.md"

    def test_a_required_name_reads_the_state_dir_copy_before_the_default(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.prompts.mkdir(parents=True)
        (profile.paths.prompts / "welcome.md").write_text(" ", encoding="utf-8")
        result = PromptFileCheck(required_names=["WELCOME"]).run(PreflightContext(profile=profile))
        assert result.ok is False and result.fatal is True
        assert str(profile.paths.prompts / "welcome.md") in result.detail




class TestWorkdirCheck:
    def test_fails_when_no_job_slot(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path, work_root=str(tmp_path / "work" / "missing"))
        check = WorkdirCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "없다" in result.detail

    def test_fails_when_job_slot_is_inside_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        work_root = home / "work"
        work_root.mkdir()
        profile = make_profile(tmp_path, work_root=str(work_root))
        check = WorkdirCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "홈 안" in result.detail

    def test_sibling_slot_with_overlapping_name_is_not_inside_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A prefix string compare would read /Users/example-work as inside /Users/example."""
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        work_root = tmp_path / "home-work"
        work_root.mkdir()
        profile = make_profile(tmp_path, work_root=str(work_root))
        result = WorkdirCheck().run(PreflightContext(profile=profile))
        assert result.ok is True, result.detail

    def test_fails_when_claude_md_exists(self, tmp_path: Path) -> None:
        # isolate_home points Path.home() at tmp_path, so "outside home" must live outside tmp_path.
        work_root = tmp_path.parent / "outside_home_claude_md" / "work"
        work_root.mkdir(parents=True)
        (work_root / "CLAUDE.md").write_text("x", encoding="utf-8")
        profile = make_profile(tmp_path, work_root=str(work_root))
        check = WorkdirCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "CLAUDE.md" in result.detail

    def test_normal_passes(self, tmp_path: Path) -> None:
        work_root = tmp_path.parent / "outside_home_normal" / "work"
        work_root.mkdir(parents=True)
        profile = make_profile(tmp_path, work_root=str(work_root))
        check = WorkdirCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True




class TestEngineBinaryCheck:
    def test_a_missing_absolute_path_executable_file_fails(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        check = EngineBinaryCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "1차" in result.detail

    def test_an_existing_absolute_path_executable_file_passes(self, tmp_path: Path) -> None:
        binary = tmp_path / "claude_bin"
        make_executable(binary)
        profile = make_profile(
            tmp_path,
            primary_engine={"type": "claude", "binary": str(binary), "model": "m"},
        )
        check = EngineBinaryCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_name_found_via_path_checked_with_which(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path,
            primary_engine={"type": "codex", "binary": "python3", "model": "m"},
        )
        check = EngineBinaryCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_secondary_engine_is_also_confirmed(self, tmp_path: Path) -> None:
        binary = tmp_path / "claude_bin"
        make_executable(binary)
        profile = make_profile(
            tmp_path,
            primary_engine={"type": "claude", "binary": str(binary), "model": "m"},
            fallback_engine={
                "type": "codex",
                "binary": str(tmp_path / "no_such_binary"),
                "model": "m2",
            },
        )
        check = EngineBinaryCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "2차" in result.detail




class TestMcpCredentialCheck:
    """An unresolved reference leaves the MCP server with an empty credential, so catch it at boot."""

    def _profile(self, tmp_path: Path, value: str) -> Profile:
        return make_profile(
            tmp_path,
            mcp_servers={"깃허브": {"command": "서버", "env": {"GITHUB_TOKEN": value}}},
        )

    def test_passes_when_released(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GH", "값")
        result = McpCredentialCheck().run(PreflightContext(profile=self._profile(tmp_path, "${env:GH}")))
        assert result.ok is True

    def test_unresolved_says_which_server(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GH", raising=False)
        result = McpCredentialCheck().run(PreflightContext(profile=self._profile(tmp_path, "${env:GH}")))
        assert result.ok is False
        assert "깃허브" in result.detail

    def test_nothing_to_see_if_no_server(self, tmp_path: Path) -> None:
        result = McpCredentialCheck().run(PreflightContext(profile=make_profile(tmp_path)))
        assert result.ok is True


class TestProfilePermissionCheck:
    """A profile can hold private values such as MCP server env, which loading cannot all screen out."""

    def _profile_file(self, tmp_path: Path, mode: int, *, mcp_env: bool = True) -> Profile:
        path = tmp_path / "example.json"
        data = {
            "name": "example",
            "primary_engine": {"type": "claude", "binary": str(tmp_path / "claude_bin"), "model": "m"},
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"),
        }
        if mcp_env:
            data["mcp_servers"] = {"어딘가": {"command": "node", "env": {"API_BASE": "https://x"}}}
        path.write_text(json.dumps(data), encoding="utf-8")
        path.chmod(mode)
        return Profile.load("example", [tmp_path])

    def test_passes_if_owner_only(self, tmp_path: Path) -> None:
        profile = self._profile_file(tmp_path, 0o600)
        result = ProfilePermissionCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_warns_if_others_can_read_it(self, tmp_path: Path) -> None:
        profile = self._profile_file(tmp_path, 0o644)
        result = ProfilePermissionCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is False
        assert "644" in result.detail

    def test_without_a_value_to_mask_permission_is_not_looked_at(self, tmp_path: Path) -> None:
        """Profiles live in the repo, so warning on ones with nothing to hide would warn forever."""
        profile = self._profile_file(tmp_path, 0o644, mcp_env=False)
        result = ProfilePermissionCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_does_not_judge_when_path_unknown(self, tmp_path: Path) -> None:
        """A profile built by from_dict has no source file; counting that as a violation invents a defect."""
        result = ProfilePermissionCheck().run(PreflightContext(profile=make_profile(tmp_path)))
        assert result.ok is True


class TestMcpServerCheck:
    """The subject of the check is the MCP servers declared by the profile, not any state-dir file."""

    @staticmethod
    def attaches_server(tmp_path: Path, **server):
        return make_profile(tmp_path, mcp_servers=server)

    def test_no_declared_server_only_warns_and_does_not_block_startup(self, tmp_path: Path) -> None:
        result = McpServerCheck().run(PreflightContext(profile=make_profile(tmp_path)))
        assert result.ok is True
        assert result.fatal is False

    def test_server_without_executable_file_fails(self, tmp_path: Path) -> None:
        profile = self.attaches_server(tmp_path, broken={"command": str(tmp_path / "no_such")})
        result = McpServerCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "broken" in result.detail
        assert "실행 파일 없음" in result.detail

    def test_fails_when_shebang_interpreter_not_found_on_path(self, tmp_path: Path) -> None:
        script = tmp_path / "server.js"
        script.write_text(
            "#!/usr/bin/env definitely-not-on-path\nconsole.log(1)\n", encoding="utf-8"
        )
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        profile = self.attaches_server(tmp_path, **{"js-server": {"command": str(script)}})
        result = McpServerCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "definitely-not-on-path" in result.detail

    def test_remote_server_is_skipped(self, tmp_path: Path) -> None:
        """A url-only server has no executable to verify."""
        profile = self.attaches_server(tmp_path, **{"url-only": {"url": "https://example.test"}})
        result = McpServerCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_a_disabled_server_is_skipped(self, tmp_path: Path) -> None:
        """A disabled server attaches to no engine, so failing on it would block boot for nothing."""
        profile = self.attaches_server(
            tmp_path, off={"command": str(tmp_path / "no_such"), "disabled": True}
        )
        result = McpServerCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_a_normal_server_passes(self, tmp_path: Path) -> None:
        binary = tmp_path / "ok_server"
        make_executable(binary)
        profile = self.attaches_server(tmp_path, ok={"command": str(binary)})
        result = McpServerCheck().run(PreflightContext(profile=profile))
        assert result.ok is True


class TestEngineSettingsCheck:
    """build_command reads the settings file per request, so a broken file fails every request after boot."""

    @staticmethod
    def writes(profile, name: str, content: str) -> None:
        path = profile.paths.engine_settings(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def test_missing_default_file_warns_but_does_not_block_startup(self, tmp_path: Path) -> None:
        """A freshly installed bot has no operational file yet, which must not block boot."""
        result = EngineSettingsCheck().run(PreflightContext(profile=make_profile(tmp_path)))
        assert result.ok is False
        assert result.fatal is False

    def test_passes_when_default_file_exists(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        self.writes(profile, "claude", '{"permissions": {"deny": ["Bash"]}}')
        assert EngineSettingsCheck().run(PreflightContext(profile=profile)).ok is True

    def test_a_broken_file_blocks_startup(self, tmp_path: Path) -> None:
        """Not booting is better than running without the operator's deny rules loaded."""
        profile = make_profile(tmp_path)
        self.writes(profile, "claude", "json 이 아니다")
        result = EngineSettingsCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True

    def test_blocks_even_if_the_overlay_is_broken(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        self.writes(profile, "claude", "{}")
        self.writes(profile, "claude.general", '{"permissions": []}')
        result = EngineSettingsCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True
        assert "general" in result.detail

    def test_skipped_when_claude_unused(self, tmp_path: Path) -> None:
        """codex and gemini separate user settings by per-bot home and never read this file."""
        profile = make_profile(
            tmp_path,
            primary_engine={"type": "codex", "binary": str(tmp_path / "codex_bin"), "model": "m"},
        )
        assert EngineSettingsCheck().run(PreflightContext(profile=profile)).ok is True

    def test_file_vanishing_after_pass_blocks_next_check(self, tmp_path: Path) -> None:
        """Reading a later-deleted file as merely absent would only warn, letting the bot run without deny."""
        profile = make_profile(tmp_path)
        self.writes(profile, "claude", '{"permissions": {"deny": ["Bash"]}}')
        assert EngineSettingsCheck().run(PreflightContext(profile=profile)).ok is True

        profile.paths.engine_settings("claude").unlink()
        result = EngineSettingsCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True
        assert "사라" in result.detail




class _AlwaysOk(PreflightCheck):
    name = "always_ok"

    def run(self, ctx: PreflightContext) -> CheckResult:
        return CheckResult(ok=True, detail="ok")


class _AlwaysFatalFail(PreflightCheck):
    name = "always_fatal_fail"

    def run(self, ctx: PreflightContext) -> CheckResult:
        return CheckResult(ok=False, detail="fatal 실패")


class _AlwaysWarn(PreflightCheck):
    name = "always_warn"

    def run(self, ctx: PreflightContext) -> CheckResult:
        return CheckResult(ok=False, detail="경고만", fatal=False)


class TestPreflightRunner:
    def test_all_passing_means_startable(self, tmp_path: Path) -> None:
        runner = PreflightRunner([_AlwaysOk(), _AlwaysOk()])
        report = runner.run_all(PreflightContext(profile=make_profile(tmp_path)))
        assert report.bootable is True
        assert report.failures() == ()

    def test_fatal_failure_means_cannot_start(self, tmp_path: Path) -> None:
        runner = PreflightRunner([_AlwaysOk(), _AlwaysFatalFail()])
        report = runner.run_all(PreflightContext(profile=make_profile(tmp_path)))
        assert report.bootable is False
        assert len(report.fatal_failures()) == 1

    def test_only_warnings_can_start(self, tmp_path: Path) -> None:
        runner = PreflightRunner([_AlwaysOk(), _AlwaysWarn()])
        report = runner.run_all(PreflightContext(profile=make_profile(tmp_path)))
        assert report.bootable is True
        assert len(report.failures()) == 1

    def test_runs_everything_without_stopping_at_first_failure(self, tmp_path: Path) -> None:
        runner = PreflightRunner([_AlwaysFatalFail(), _AlwaysOk(), _AlwaysWarn()])
        report = runner.run_all(PreflightContext(profile=make_profile(tmp_path)))
        assert len(report.results) == 3




def write_channels(profile: Profile, data: dict) -> None:
    path = profile.paths.channels
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class TestOwnerSettingsInertCheck:
    def test_passes_without_config(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        check = OwnerSettingsInertCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_channel_model_applies_to_the_owner_too_so_no_warning(self, tmp_path: Path) -> None:
        """AccessPolicy.model_for applies the channel model to the owner too, so it is not an inert setting."""
        profile = make_profile(
            tmp_path,
            primary_engine={
                "type": "claude",
                "binary": str(tmp_path / "claude_bin"),
                "model": "sonnet",
                "model_owner": "opus",
            },
        )
        write_channels(profile, {
            "C1": {"name": "잡담방", "model": "haiku"},
            "C2": {"name": "조언방", "advisor": {"executor": "haiku"}},
        })
        check = OwnerSettingsInertCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_warning_when_effort_below_owner_floor(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        write_channels(profile, {"C1": {"name": "잡담방", "effort": "low"}})
        check = OwnerSettingsInertCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "잡담방" in result.detail
        assert "low" in result.detail

    def test_owner_effort_at_or_above_floor_does_not_warn(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        write_channels(profile, {"C1": {"name": "분석방", "effort": "high"}})
        check = OwnerSettingsInertCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_warning_emitted_on_codex_engine_too(self, tmp_path: Path) -> None:
        """AccessPolicy ignores a low owner effort for every engine type, while channel model still applies."""
        profile = make_profile(
            tmp_path,
            primary_engine={"type": "codex", "binary": "python3", "model": "m"},
        )
        write_channels(profile, {"C1": {"name": "잡담방", "model": "haiku", "effort": "low"}})
        check = OwnerSettingsInertCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "haiku" not in result.detail
        assert "low" in result.detail




class TestEngineHomeCredentialCheck:
    """A per-bot home starts with no login files, and a missing copy only shows as the engine not answering."""

    def _build_profile(self, tmp_path: Path, engine: str, home: Path) -> Profile:
        return make_profile(
            tmp_path,
            primary_engine={
                "type": engine,
                "binary": str(tmp_path / "bin"),
                "model": "m",
                "home_dir": str(home),
            },
        )

    def test_not_a_check_target_when_home_is_not_separated(self, tmp_path: Path) -> None:
        result = EngineHomeCredentialCheck().run(PreflightContext(make_profile(tmp_path)))
        assert result.ok

    def test_blocks_when_codex_home_has_no_auth_json(self, tmp_path: Path) -> None:
        home_dir = tmp_path / "codex-home"
        home_dir.mkdir()
        result = EngineHomeCredentialCheck().run(
            PreflightContext(self._build_profile(tmp_path, "codex", home_dir))
        )
        assert not result.ok
        assert result.fatal
        assert "auth.json" in result.detail

    def test_passes_when_codex_home_has_auth_json(self, tmp_path: Path) -> None:
        home_dir = tmp_path / "codex-home"
        home_dir.mkdir()
        credential = home_dir / "auth.json"
        credential.write_text("{}", encoding="utf-8")
        credential.chmod(0o600)
        result = EngineHomeCredentialCheck().run(
            PreflightContext(self._build_profile(tmp_path, "codex", home_dir))
        )
        assert result.ok

    def test_blocks_if_another_user_can_read_it(self, tmp_path: Path) -> None:
        home_dir = tmp_path / "codex-home"
        home_dir.mkdir()
        credential = home_dir / "auth.json"
        credential.write_text("{}", encoding="utf-8")
        credential.chmod(0o604)
        result = EngineHomeCredentialCheck().run(
            PreflightContext(self._build_profile(tmp_path, "codex", home_dir))
        )
        assert not result.ok
        assert "권한" in result.detail

    def test_it_passes_even_without_a_gemini_token_file(self, tmp_path: Path) -> None:
        """agy also reads the same login from the macOS keychain, so a missing file is not a failure."""
        home_dir = tmp_path / "gemini-home"
        home_dir.mkdir()
        result = EngineHomeCredentialCheck().run(
            PreflightContext(self._build_profile(tmp_path, "gemini", home_dir))
        )
        assert result.ok

    def test_with_a_gemini_token_file_the_permission_is_checked(self, tmp_path: Path) -> None:
        """The file is optional, but a copy readable by others is still a leak."""
        home_dir = tmp_path / "gemini-home"
        credential = home_dir / GeminiEnvironmentPolicy.OPTIONAL_CREDENTIAL_FILES[0][0]
        credential.parent.mkdir(parents=True)
        credential.write_text("t", encoding="utf-8")
        credential.chmod(0o604)
        result = EngineHomeCredentialCheck().run(
            PreflightContext(self._build_profile(tmp_path, "gemini", home_dir))
        )
        assert not result.ok
        assert "권한" in result.detail
        credential.chmod(0o600)
        assert EngineHomeCredentialCheck().run(
            PreflightContext(self._build_profile(tmp_path, "gemini", home_dir))
        ).ok

    def test_also_blocks_files_owner_cannot_read(self, tmp_path: Path) -> None:
        """Modes 000 and 100 have no group/other bits, so they slip past a permission check."""
        home_dir = tmp_path / "codex-home"
        home_dir.mkdir()
        credential = home_dir / "auth.json"
        credential.write_text("{}", encoding="utf-8")
        for permission in (0o000, 0o100):
            credential.chmod(permission)
            result = EngineHomeCredentialCheck().run(
                PreflightContext(self._build_profile(tmp_path, "codex", home_dir))
            )
            assert not result.ok, oct(permission)
            assert "읽을 수 없다" in result.detail
        credential.chmod(0o600)

    def test_claude_does_not_support_splitting_home_itself(self, tmp_path: Path) -> None:
        """claude uses the keychain and CLAUDE_CODE_OAUTH_TOKEN, so it declares no credential files."""
        assert ClaudeEnvironmentPolicy.CREDENTIAL_FILES == ()
        with pytest.raises(ConfigError):
            ClaudeEnvironmentPolicy(profile_name="example", home_dir=tmp_path)

    def test_blocks_when_home_is_given_to_an_engine_that_cannot_separate_home(self, tmp_path: Path) -> None:
        """Passing just because the credential list is empty would call it bootable and fail on request one."""
        home_dir = tmp_path / "claude-home"
        home_dir.mkdir()
        result = EngineHomeCredentialCheck().run(
            PreflightContext(self._build_profile(tmp_path, "claude", home_dir))
        )
        assert not result.ok
        assert "봇별 홈" in result.detail

    def test_guidance_includes_source_path_to_copy(self, tmp_path: Path) -> None:
        home_dir = tmp_path / "codex-home"
        home_dir.mkdir()
        result = EngineHomeCredentialCheck().run(
            PreflightContext(self._build_profile(tmp_path, "codex", home_dir))
        )
        assert "~/.codex/auth.json" in result.detail

    def test_secondary_engine_home_is_also_viewed(self, tmp_path: Path) -> None:
        home_dir = tmp_path / "codex-home"
        home_dir.mkdir()
        profile = make_profile(
            tmp_path,
            fallback_engine={
                "type": "codex",
                "binary": str(tmp_path / "bin"),
                "model": "m",
                "home_dir": str(home_dir),
            },
        )
        result = EngineHomeCredentialCheck().run(PreflightContext(profile))
        assert not result.ok
        assert "2차" in result.detail

    def test_an_unknown_engine_skips_the_check(self, tmp_path: Path) -> None:
        result = EngineHomeCredentialCheck().run(
            PreflightContext(self._build_profile(tmp_path, "없는엔진", tmp_path / "홈"))
        )
        assert result.ok




class TestToolEnforcementCheckReadsProfileValue:
    @staticmethod
    def result(tmp_path: Path, sandbox: str | None):
        from slack_cli_agent.preflight.check import PreflightContext
        from slack_cli_agent.preflight.checks import ToolAllowlistEnforcementCheck

        options = {"sandbox": sandbox} if sandbox else {}
        profile = make_profile(
            tmp_path,
            primary_engine={"type": "codex", "binary": "codex", "model": "gpt-5", "options": options},
        )
        return ToolAllowlistEnforcementCheck().run(PreflightContext(profile=profile))

    def test_guidance_differs_between_read_only_profile_and_full_access_profile(self, tmp_path: Path) -> None:
        read_only = self.result(tmp_path, "read-only")
        full_access = self.result(tmp_path, None)
        assert read_only.detail != full_access.detail

    def test_full_access_states_that_nothing_is_blocked(self, tmp_path: Path) -> None:
        assert "none" in self.result(tmp_path, None).detail


class TestPreflightSuite:
    def test_standard_check_carries_the_whole_set(self) -> None:
        from slack_cli_agent.preflight.suite import PreflightSuite

        names = [c.name for c in PreflightSuite().checks]
        assert names == [
            "workdir",
            "engine_binary",
            "engine_home_credentials",
            "mcp_server",
            "mcp_own_dir",
            "engine_settings",
            "prompt_files",
            "agent_files",
            "channel_settings_readable",
            "owner_settings_inert",
            "profile_permissions",
            "tool_allowlist_enforcement",
            "usage_check_command",
            "profile_unknown_keys",
            "channel_unknown_keys",
            "channel_user_tools",
            "mcp_credentials",
            "core_import",
            "source_tree",
            # plugin_compile is the py_compile gate of apply.sh and comes before the name check.
            "plugin_compile",
            "plugin_ast_names",
            "skill_symlinks",
            "skill_ids",
            "codex_config_load",
            "mcp_script_ownership",
            "full_disk_access",
            "keychain_backend",
            "prompt_tool_consistency",
            "duplicate_mcp_systems",
            "script_capability_grade",
            "slack_api_registration",
        ]

    def test_additional_argument_is_reflected_in_actual_check(self, tmp_path: Path) -> None:
        from slack_cli_agent.preflight.suite import PreflightSuite

        profile = make_profile(tmp_path)
        default = {r.detail for r in PreflightSuite().run(profile).results}
        addition = {
            r.detail
            for r in PreflightSuite(
                required_prompts=["없는프롬프트"],
                extra_workdirs=["없는자리"],
            )
            .run(profile)
            .results
        }
        assert any("없는프롬프트" in d for d in addition)
        assert any("없는자리" in d for d in addition)
        assert not any("없는프롬프트" in d for d in default)

    def test_it_produces_a_report(self, tmp_path: Path) -> None:
        from slack_cli_agent.preflight.suite import PreflightSuite

        report = PreflightSuite().run(make_profile(tmp_path))
        assert len(report.results) == len(PreflightSuite().checks)

    def test_prints_result_with_check_name(self, tmp_path: Path) -> None:
        import io

        from slack_cli_agent.preflight.suite import PreflightSuite

        suite = PreflightSuite()
        out = io.StringIO()
        report = suite.run(make_profile(tmp_path))
        suite.report_to(report, out)
        body = out.getvalue()
        for check in suite.checks:
            assert check.name in body
        assert "기동 불가" in body

    def test_pass_outputs_startable(self, tmp_path: Path) -> None:
        import io

        from slack_cli_agent.preflight.runner import PreflightReport
        from slack_cli_agent.preflight.suite import PreflightSuite

        suite = PreflightSuite()
        out = io.StringIO()
        report = PreflightReport(
            results=tuple(CheckResult(ok=True, detail="통과") for _ in suite.checks)
        )
        suite.report_to(report, out)
        assert "기동 가능" in out.getvalue()

    def test_whole_output_is_in_the_fixed_form(self) -> None:
        import io

        from slack_cli_agent.preflight.runner import PreflightReport
        from slack_cli_agent.preflight.suite import PreflightSuite

        suite = PreflightSuite()
        results = [CheckResult(ok=True, detail="좋음") for _ in suite.checks]
        results[1] = CheckResult(ok=False, detail="나쁨")
        results[2] = CheckResult(ok=False, detail="주의", fatal=False)
        out = io.StringIO()
        suite.report_to(PreflightReport(results=tuple(results)), out)
        assert out.getvalue() == (
            "[통과] workdir : 좋음\n"
            "[실패] engine_binary : 나쁨\n"
            "[경고] engine_home_credentials : 주의\n"
            "[통과] mcp_server : 좋음\n"
            "[통과] mcp_own_dir : 좋음\n"
            "[통과] engine_settings : 좋음\n"
            "[통과] prompt_files : 좋음\n"
            "[통과] agent_files : 좋음\n"
            "[통과] channel_settings_readable : 좋음\n"
            "[통과] owner_settings_inert : 좋음\n"
            "[통과] profile_permissions : 좋음\n"
            "[통과] tool_allowlist_enforcement : 좋음\n"
            "[통과] usage_check_command : 좋음\n"
            "[통과] profile_unknown_keys : 좋음\n"
            "[통과] channel_unknown_keys : 좋음\n"
            "[통과] channel_user_tools : 좋음\n"
            "[통과] mcp_credentials : 좋음\n"
            "[통과] core_import : 좋음\n"
            "[통과] source_tree : 좋음\n"
            "[통과] plugin_compile : 좋음\n"
            "[통과] plugin_ast_names : 좋음\n"
            "[통과] skill_symlinks : 좋음\n"
            "[통과] skill_ids : 좋음\n"
            "[통과] codex_config_load : 좋음\n"
            "[통과] mcp_script_ownership : 좋음\n"
            "[통과] full_disk_access : 좋음\n"
            "[통과] keychain_backend : 좋음\n"
            "[통과] prompt_tool_consistency : 좋음\n"
            "[통과] duplicate_mcp_systems : 좋음\n"
            "[통과] script_capability_grade : 좋음\n"
            "[통과] slack_api_registration : 좋음\n"
            "기동 불가\n"
        )

    def test_messages_does_not_append_result_to_the_verdict_line(self) -> None:
        from slack_cli_agent.preflight.runner import PreflightReport
        from slack_cli_agent.preflight.suite import PreflightSuite

        suite = PreflightSuite()
        results = tuple(CheckResult(ok=True, detail="좋음") for _ in suite.checks)
        pair = list(suite.messages(PreflightReport(results=results)))
        assert [r for r, _ in pair[:-1]] == list(results)
        assert pair[-1][0] is None
        assert pair[-1][1] == "기동 가능"

    def test_warning_displays_differently_from_failure(self, tmp_path: Path) -> None:
        import io

        from slack_cli_agent.preflight.runner import PreflightReport
        from slack_cli_agent.preflight.suite import PreflightSuite

        suite = PreflightSuite()
        out = io.StringIO()
        results = [CheckResult(ok=True, detail="통과") for _ in suite.checks]
        results[0] = CheckResult(ok=False, detail="주의", fatal=False)
        suite.report_to(PreflightReport(results=tuple(results)), out)
        body = out.getvalue()
        assert "[경고]" in body
        assert "[실패]" not in body
        assert "기동 가능" in body


class _raising_check(PreflightCheck):
    name = "터지는점검"

    def run(self, ctx: PreflightContext) -> CheckResult:
        raise OSError("디스크가 응답하지 않음")


class TestRunnerExceptionHandling:
    def test_converts_exception_into_fatal_result(self, tmp_path: Path) -> None:
        runner = PreflightRunner([_raising_check()])
        report = runner.run_all(PreflightContext(profile=make_profile(tmp_path)))
        assert report.bootable is False
        assert "디스크가 응답하지 않음" in report.results[0].detail

    def test_exception_with_empty_reason_still_keeps_kind(self, tmp_path: Path) -> None:
        """Several builtin exceptions have an empty str(exc); using it as is leaves the reason the operator sees blank.
        """

        class _silently_raising_check(PreflightCheck):
            name = "조용히터지는점검"

            def run(self, ctx: PreflightContext) -> CheckResult:
                raise RecursionError

        report = PreflightRunner([_silently_raising_check()]).run_all(
            PreflightContext(profile=make_profile(tmp_path))
        )
        assert "RecursionError" in report.results[0].detail

    def test_remaining_checks_run_even_after_blow_up(self, tmp_path: Path) -> None:
        runner = PreflightRunner([_raising_check(), _AlwaysOk()])
        report = runner.run_all(PreflightContext(profile=make_profile(tmp_path)))
        assert len(report.results) == 2
        assert report.results[1].ok is True


class TestCheckListInjection:
    def _build_profile(self, tmp_path: Path) -> Profile:
        return Profile.from_dict(
            {
                "name": "example",
                "primary_engine": {"type": "claude", "binary": "claude", "model": "m"},
                "owner_user_id": "U1",
                "troubleshoot_channel": "C1",
                "state_dir": str(tmp_path / "state"),
            }
        )

    def test_only_the_injected_checks_run(self, tmp_path: Path) -> None:
        from preflight_support import pinned_check

        from slack_cli_agent.preflight.suite import PreflightSuite

        suite = PreflightSuite(checks=(pinned_check(ok=True),))
        assert [c.name for c in suite.checks] == ["고정"]
        assert suite.run(self._build_profile(tmp_path)).bootable is True

    def test_even_with_injection_the_verdict_and_output_use_the_real_ones(self, tmp_path: Path) -> None:
        import io

        from preflight_support import pinned_check

        from slack_cli_agent.preflight.suite import PreflightSuite

        suite = PreflightSuite(checks=(pinned_check(ok=False),))
        report = suite.run(self._build_profile(tmp_path))
        output = io.StringIO()
        suite.report_to(report, output)
        assert "[실패] 고정" in output.getvalue()
        assert "기동 불가" in output.getvalue()

    def test_not_injected_uses_standard_check(self, tmp_path: Path) -> None:
        from slack_cli_agent.preflight.suite import PreflightSuite

        assert len(PreflightSuite().checks) > 1

    def test_the_test_double_does_not_touch_private_names(self) -> None:
        import inspect

        import preflight_support

        assert "_checks" not in inspect.getsource(preflight_support)




class TestToolAllowlistEnforcementCheck:
    def test_claude_passes_because_it_enforces_allowlist(self, tmp_path: Path) -> None:
        result = ToolAllowlistEnforcementCheck().run(
            PreflightContext(profile=make_profile(tmp_path))
        )
        assert result.ok is True

    def test_it_states_that_gemini_enforces_nothing(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path,
            primary_engine={"type": "gemini", "binary": str(tmp_path / "agy"), "model": "m"},
        )
        result = ToolAllowlistEnforcementCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is False
        assert "gemini" in result.detail
        assert "none" in result.detail

    def test_codex_notes_sandbox_is_a_different_axis(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path,
            primary_engine={
                "type": "codex",
                "binary": str(tmp_path / "codex"),
                "model": "m",
                "options": {"sandbox": "workspace-write"},
            },
        )
        result = ToolAllowlistEnforcementCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "coarse_sandbox" in result.detail

    def test_secondary_engine_is_viewed_together_too(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path,
            fallback_engine={"type": "codex", "binary": str(tmp_path / "codex"), "model": "m"},
        )
        result = ToolAllowlistEnforcementCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "2차" in result.detail

    def test_with_an_unknown_engine_no_verdict_is_made(self, tmp_path: Path) -> None:
        """An engine added by a plugin is not in this list; reading that as no enforcement gives a false warning."""
        profile = make_profile(
            tmp_path,
            primary_engine={"type": "플러그인엔진", "binary": str(tmp_path / "x"), "model": "m"},
        )
        result = ToolAllowlistEnforcementCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_claude_with_mcp_server_attached_reports_server_granularity(self, tmp_path: Path) -> None:
        """Naming one MCP server's tool in the allowlist opens the whole server, so it must not read as a plain pass."""
        profile = make_profile(tmp_path, mcp_servers={"jira": {"command": "jira-mcp"}})
        result = ToolAllowlistEnforcementCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is False
        assert "MCP" in result.detail
        assert "server_scoped_allowlist" in result.detail

    def test_passes_with_only_disabled_mcp_servers(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path, mcp_servers={"jira": {"command": "jira-mcp", "disabled": True}}
        )
        result = ToolAllowlistEnforcementCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_is_in_the_standard_check_list(self) -> None:
        names = [check.name for check in PreflightSuite().checks]
        assert ToolAllowlistEnforcementCheck.name in names


class TestUsageCheckCommandCheck:
    def test_without_a_command_it_is_not_a_check_target(self, tmp_path: Path) -> None:
        from slack_cli_agent.preflight.checks import UsageCheckCommandCheck

        result = UsageCheckCommandCheck().run(PreflightContext(profile=make_profile(tmp_path)))

        assert result.ok is True

    def test_a_missing_absolute_path_executable_file_fails(self, tmp_path: Path) -> None:
        from slack_cli_agent.preflight.checks import UsageCheckCommandCheck

        profile = make_profile(
            tmp_path, usage_check_command=[str(tmp_path / "no_such"), "--check"]
        )

        result = UsageCheckCommandCheck().run(PreflightContext(profile=profile))

        assert result.ok is False
        assert "no_such" in result.detail
        assert result.fatal is False

    def test_fails_without_execute_permission(self, tmp_path: Path) -> None:
        from slack_cli_agent.preflight.checks import UsageCheckCommandCheck

        binary = tmp_path / "usage.py"
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        binary.chmod(0o600)
        profile = make_profile(tmp_path, usage_check_command=[str(binary)])

        result = UsageCheckCommandCheck().run(PreflightContext(profile=profile))

        assert result.ok is False
        assert "실행 권한" in result.detail

    def test_passes_when_executable_file_exists(self, tmp_path: Path) -> None:
        from slack_cli_agent.preflight.checks import UsageCheckCommandCheck

        binary = tmp_path / "usage.py"
        make_executable(binary)
        profile = make_profile(tmp_path, usage_check_command=[str(binary), "--check"])

        result = UsageCheckCommandCheck().run(PreflightContext(profile=profile))

        assert result.ok is True

    def test_name_found_via_path_checked_with_which(self, tmp_path: Path) -> None:
        from slack_cli_agent.preflight.checks import UsageCheckCommandCheck

        profile = make_profile(tmp_path, usage_check_command=["python3", "-V"])

        result = UsageCheckCommandCheck().run(PreflightContext(profile=profile))

        assert result.ok is True


class TestChannelUserToolsCheck:
    def _check(self):  # type: ignore[no-untyped-def]
        from slack_cli_agent.preflight.checks import ChannelUserToolsCheck

        return ChannelUserToolsCheck()

    def test_passes_when_there_is_no_table(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        write_channels(profile, {"C1": {"name": "잡담방"}})

        assert self._check().run(PreflightContext(profile=profile)).ok is True

    def test_passes_if_user_id_form(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        write_channels(
            profile, {"C1": {"name": "잡담방", "user_tools": {"U012ABC": ["Bash(a.sh:*)"]}}}
        )

        assert self._check().run(PreflightContext(profile=profile)).ok is True

    def test_warns_if_not_user_id_form(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        write_channels(
            profile, {"C1": {"name": "잡담방", "user_tools": {"홍길동": ["Bash(a.sh:*)"]}}}
        )

        result = self._check().run(PreflightContext(profile=profile))

        assert result.ok is False
        assert result.fatal is False
        assert "홍길동" in result.detail
        assert "잡담방" in result.detail

    def test_warns_if_the_tool_list_is_empty(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        write_channels(profile, {"C1": {"name": "잡담방", "user_tools": {"U012ABC": []}}})

        result = self._check().run(PreflightContext(profile=profile))

        assert result.ok is False
        assert "U012ABC" in result.detail


class TestProfileUnknownKeysCheck:
    def write(self, tmp_path: Path, data: dict) -> Profile:
        base = {
            "name": "example",
            "primary_engine": {
                "type": "claude",
                "binary": str(tmp_path / "claude_bin"),
                "model": "m",
            },
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"),
        }
        base.update(data)
        (tmp_path / "example.json").write_text(json.dumps(base), encoding="utf-8")
        return Profile.load("example", [tmp_path])

    def test_it_reports_an_unknown_top_level_key(self, tmp_path: Path) -> None:
        profile = self.write(tmp_path, {"owner_dm_id": "D1"})
        result = ProfileUnknownKeysCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is False
        assert "owner_dm_id" in result.detail

    def test_unknown_keys_in_the_settings_block_are_also_reported(self, tmp_path: Path) -> None:
        profile = self.write(tmp_path, {"settings": {"owner_only_channel": ["C1"]}})
        result = ProfileUnknownKeysCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "owner_only_channel" in result.detail
        assert "settings" in result.detail

    def test_only_known_keys_pass_through(self, tmp_path: Path) -> None:
        profile = self.write(
            tmp_path, {"owner_dm": "D1", "settings": {"owner_only_channels": ["C1"]}}
        )
        result = ProfileUnknownKeysCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_does_not_judge_profile_not_from_file(self, tmp_path: Path) -> None:
        """A profile the web console built in memory has no source to read; reading that as a missing key gives a false
        warning.
        """
        result = ProfileUnknownKeysCheck().run(PreflightContext(profile=make_profile(tmp_path)))
        assert result.ok is True

    def test_does_not_judge_when_source_unreadable(self, tmp_path: Path) -> None:
        profile = self.write(tmp_path, {})
        (tmp_path / "example.json").unlink()
        result = ProfileUnknownKeysCheck().run(PreflightContext(profile=profile))
        assert result.ok is True


class TestProfileKnownKeys:
    def test_all_keys_from_dict_reads_are_included(self) -> None:
        """If KNOWN_KEYS drifts from from_dict, this check reports valid settings as typos; keys must be added in both
        places.
        """
        import inspect
        import re as _re

        source = inspect.getsource(Profile.from_dict) + inspect.getsource(Profile._under)
        read = set(_re.findall(r'data\.get\(\s*"([a-z_]+)"', source))
        read |= set(_re.findall(r'_under\(data,\s*"([a-z_]+)"', source))
        assert read, "from_dict 에서 읽는 키를 하나도 못 찾았다"
        assert read <= PROFILE_KNOWN_KEYS


class TestChannelSettingsReadableCheck:
    def test_passes_without_config(self, tmp_path: Path) -> None:
        result = ChannelSettingsReadableCheck().run(PreflightContext(profile=make_profile(tmp_path)))
        assert result.ok is True

    def test_readable_value_passes(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        write_channels(profile, {"C1": {"name": "잡담방", "tool_enforcement": "strict"}})
        result = ChannelSettingsReadableCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_invalid_value_warns_with_channel(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        write_channels(profile, {"C1": {"name": "잡담방", "tool_enforcement": "strcit"}})
        result = ChannelSettingsReadableCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is False
        assert "C1" in result.detail
        assert "strcit" in result.detail

    def test_warning_does_not_block_boot(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        write_channels(profile, {"C1": {"tool_enforcement": 3}, "C2": {"mode": "helpdesk"}})
        result = ChannelSettingsReadableCheck().run(PreflightContext(profile=profile))
        assert result.fatal is False


class TestStartupCapturesDenyBaseline:
    def test_clearing_deny_after_the_review_blocks_that_level(self, tmp_path: Path) -> None:
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import (
            load_merged_settings,
            reset_settings_ledger,
        )
        from slack_cli_agent.preflight.check import PreflightContext
        from slack_cli_agent.preflight.checks import EngineSettingsCheck

        reset_settings_ledger()
        profile = make_profile(tmp_path)
        common = profile.paths.engine_settings("claude")
        common.parent.mkdir(parents=True, exist_ok=True)
        common.write_text('{"permissions": {"deny": ["Bash"]}}', encoding="utf-8")
        level = f"claude.{TrustLevel.GENERAL.name.lower()}"
        overlay = profile.paths.engine_settings(level)
        overlay.write_text('{"permissions": {"deny": ["Write"]}}', encoding="utf-8")

        assert EngineSettingsCheck().run(PreflightContext(profile=profile)).ok is True

        common.write_text("{}", encoding="utf-8")
        overlay.write_text("{}", encoding="utf-8")
        with pytest.raises(ConfigError):
            load_merged_settings(common, overlay)


class TestAgentFileCheck:
    """A broken <state>/agents file fails every claude turn; boot says so first."""

    @staticmethod
    def _agents(tmp_path: Path) -> Path:
        directory = tmp_path / "state" / "agents"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _run(self, tmp_path: Path, **overrides) -> CheckResult:
        return AgentFileCheck().run(PreflightContext(profile=make_profile(tmp_path, **overrides)))

    def test_no_agents_directory_passes(self, tmp_path: Path) -> None:
        assert self._run(tmp_path).ok

    def test_a_readable_file_passes(self, tmp_path: Path) -> None:
        (self._agents(tmp_path) / "slack.md").write_text("봇 지시", encoding="utf-8")
        assert self._run(tmp_path).ok

    @pytest.mark.parametrize("content", ["  \n", b"\xff\xfe\x00"])
    def test_a_blank_or_undecodable_file_warns(self, tmp_path: Path, content: str | bytes) -> None:
        path = self._agents(tmp_path) / "slack.md"
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        result = self._run(tmp_path)
        assert not result.ok
        assert not result.fatal
        assert str(path) in result.detail

    def test_a_dangling_link_warns(self, tmp_path: Path) -> None:
        link = self._agents(tmp_path) / "probe.md"
        link.symlink_to(tmp_path / "gone.md")
        result = self._run(tmp_path)
        assert not result.ok
        assert not result.fatal
        assert "probe.md" in result.detail

    def test_a_file_no_default_worker_reads_warns(self, tmp_path: Path) -> None:
        (self._agents(tmp_path) / "slak.md").write_text("오타", encoding="utf-8")
        result = self._run(tmp_path)
        assert not result.ok
        assert not result.fatal
        assert "slak.md" in result.detail

    def test_a_name_the_profile_defines_is_not_read_as_a_prompt(self, tmp_path: Path) -> None:
        (self._agents(tmp_path) / "slack.md").write_text("  ", encoding="utf-8")
        own = {"description": "d", "prompt": "프로필 지시"}
        detail = self._run(tmp_path, agents={"slack": own}).detail
        assert "비어 있다" not in detail
        assert "읽지 않는 파일" in detail

    def test_an_engine_without_subagents_reads_nothing(self, tmp_path: Path) -> None:
        (self._agents(tmp_path) / "slack.md").write_text("  ", encoding="utf-8")
        gemini = {"type": "gemini", "binary": str(tmp_path / "gemini_bin"), "model": "m"}
        assert self._run(tmp_path, primary_engine=gemini).ok

    def test_an_engine_without_subagents_does_not_judge_file_names(self, tmp_path: Path) -> None:
        (self._agents(tmp_path) / "slak.md").write_text("오타", encoding="utf-8")
        gemini = {"type": "gemini", "binary": str(tmp_path / "gemini_bin"), "model": "m"}
        assert self._run(tmp_path, primary_engine=gemini).ok

    def test_a_file_the_profile_points_at_is_not_reported_unused(self, tmp_path: Path) -> None:
        path = self._agents(tmp_path) / "reviewer.md"
        path.write_text("리뷰 지시", encoding="utf-8")
        own = {"description": "d", "prompt_file": str(path)}
        assert self._run(tmp_path, agents={"reviewer": own}).ok

    def test_a_broken_file_and_an_unused_name_are_both_reported(self, tmp_path: Path) -> None:
        (self._agents(tmp_path) / "slack.md").write_text(" ", encoding="utf-8")
        (self._agents(tmp_path) / "slak.md").write_text("오타", encoding="utf-8")
        detail = self._run(tmp_path).detail
        assert "slack.md" in detail
        assert "slak.md" in detail

    def test_a_broken_file_read_only_by_the_fallback_engine_is_reported(self, tmp_path: Path) -> None:
        (self._agents(tmp_path) / "slack.md").write_text(" ", encoding="utf-8")
        gemini = {"type": "gemini", "binary": str(tmp_path / "gemini_bin"), "model": "m"}
        claude = {"type": "claude", "binary": str(tmp_path / "claude_bin"), "model": "m"}
        result = self._run(tmp_path, primary_engine=gemini, fallback_engine=claude)
        assert not result.ok
        assert result.detail.count("slack.md") == 1

    @pytest.mark.parametrize(
        "agents",
        [{"slack": None}, {"slack": {"description": "d", "prompt": "프로필 지시"}}],
    )
    def test_a_file_for_a_switched_off_or_replaced_worker_is_reported_unread(self, tmp_path: Path, agents) -> None:
        (self._agents(tmp_path) / "slack.md").write_text("상태 지시", encoding="utf-8")
        result = self._run(tmp_path, agents=agents)
        assert not result.ok
        assert not result.fatal
        assert "slack.md" in result.detail

    def test_agents_false_reads_no_file_names(self, tmp_path: Path) -> None:
        (self._agents(tmp_path) / "slak.md").write_text("오타", encoding="utf-8")
        assert self._run(tmp_path, agents=False).ok

    def test_an_agents_path_that_is_a_file_passes(self, tmp_path: Path) -> None:
        (tmp_path / "state").mkdir()
        (tmp_path / "state" / "agents").write_text("x", encoding="utf-8")
        assert self._run(tmp_path).ok

    def test_the_default_suite_runs_it(self) -> None:
        assert "agent_files" in [check.name for check in PreflightSuite().checks]
