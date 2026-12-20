"""Expanded startup checks. Nine checks ported to match the observed behavior
(including failure wording) of Examplebot's check.py.

Each check must be callable and testable on its own, and degrade to a warning or skip
when the target resource is missing (never crash). Organization-specific values
(which MCP servers point at the same system, which prompt words promise which tools,
the capabilities.json tier scheme) stay out of the common skeleton and are left as
constructor injection points for the organization to fill.
"""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.preflight.check import PreflightContext
from slack_cli_agent.preflight.code_checks import CompileCheck, PluginAstCheck
from slack_cli_agent.preflight.integration_checks import (
    CodexConfigLoadCheck,
    DuplicateMcpSystemCheck,
    FullDiskAccessCheck,
    McpScriptOwnershipCheck,
    PromptToolConsistencyCheck,
    ScriptCapabilityGradeCheck,
    SkillSymlinkCheck,
    SlackApiRegistrationCheck,
)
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


def make_executable(path: Path, body: str = "#!/bin/sh\necho ok\n") -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)




class TestPluginAstCheck:
    def _install_module(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, body: str) -> None:
        pkg_dir = tmp_path / "plugin_mods"
        pkg_dir.mkdir(exist_ok=True)
        (pkg_dir / f"{name}.py").write_text(body, encoding="utf-8")
        monkeypatch.syspath_prepend(str(pkg_dir))
        import importlib

        importlib.invalidate_caches()
        sys.modules.pop(name, None)

    def test_passes_when_there_is_no_plugin(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = PluginAstCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_it_fails_if_there_is_an_undefined_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._install_module(
            tmp_path, monkeypatch, "broken_plugin_mod",
            "def handler():\n    return 어딘가에도_없는_이름\n",
        )
        profile = make_profile(tmp_path, plugins=["broken_plugin_mod"])
        result = PluginAstCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True
        assert "어딘가에도_없는_이름" in result.detail

    def test_using_only_defined_names_passes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._install_module(
            tmp_path, monkeypatch, "clean_plugin_mod",
            "import os\n\n\ndef handler(x):\n    y = x + 1\n    return os.path.join(str(y), '.')\n",
        )
        profile = make_profile(tmp_path, plugins=["clean_plugin_mod"])
        result = PluginAstCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_if_the_module_is_not_found_it_is_skipped(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path, plugins=["없는모듈_zzz_plugin"])
        result = PluginAstCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_path_with_class_attached_by_colon_also_looks_only_at_module(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._install_module(
            tmp_path, monkeypatch, "colon_plugin_mod",
            "class Plugin:\n    pass\n",
        )
        profile = make_profile(tmp_path, plugins=["colon_plugin_mod:Plugin"])
        result = PluginAstCheck().run(PreflightContext(profile=profile))
        assert result.ok is True




class TestCompileCheck:
    def _install_module(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, body: str) -> None:
        pkg_dir = tmp_path / "compile_mods"
        pkg_dir.mkdir(exist_ok=True)
        (pkg_dir / f"{name}.py").write_text(body, encoding="utf-8")
        monkeypatch.syspath_prepend(str(pkg_dir))
        import importlib

        importlib.invalidate_caches()
        sys.modules.pop(name, None)

    def test_passes_when_there_is_no_plugin(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = CompileCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_syntax_error_fails_as_fatal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._install_module(
            tmp_path, monkeypatch, "syntax_broken_plugin_mod",
            "def handler(:\n    return 1\n",
        )
        profile = make_profile(tmp_path, plugins=["syntax_broken_plugin_mod"])
        result = CompileCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True
        assert "syntax_broken_plugin_mod" in result.detail

    def test_normal_syntax_passes_even_with_an_undefined_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._install_module(
            tmp_path, monkeypatch, "names_only_plugin_mod",
            "def handler():\n    return 어딘가에도_없는_이름\n",
        )
        profile = make_profile(tmp_path, plugins=["names_only_plugin_mod"])
        result = CompileCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_if_the_module_is_not_found_it_is_skipped(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path, plugins=["없는모듈_zzz_compile"])
        result = CompileCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_path_with_class_attached_by_colon_also_looks_only_at_module(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._install_module(
            tmp_path, monkeypatch, "colon_compile_plugin_mod",
            "class Plugin:\n    pass\n",
        )
        profile = make_profile(tmp_path, plugins=["colon_compile_plugin_mod:Plugin"])
        result = CompileCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_catches_syntax_error_swallowed_by_plugin_ast_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Core regression: the same broken plugin passes PluginAstCheck (name-check only, it
        skips SyntaxError with continue) and only CompileCheck blocks it.
        """
        self._install_module(
            tmp_path, monkeypatch, "both_checks_plugin_mod",
            "def handler(\n    return 1\n",
        )
        profile = make_profile(tmp_path, plugins=["both_checks_plugin_mod"])
        ctx = PreflightContext(profile=profile)
        assert PluginAstCheck().run(ctx).ok is True
        assert CompileCheck().run(ctx).ok is False




class TestSkillSymlinkCheck:
    def test_passes_when_skill_slot_missing(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = SkillSymlinkCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_passes_when_no_symlink(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.skill_files.mkdir(parents=True)
        result = SkillSymlinkCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_a_normal_symlink_passes(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.skill_files.mkdir(parents=True)
        real = tmp_path / "real-skill"
        real.mkdir()
        (real / "SKILL.md").write_text("내용", encoding="utf-8")
        (profile.paths.skill_files / "my-skill").symlink_to(real)
        result = SkillSymlinkCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_a_broken_symlink_fails(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.skill_files.mkdir(parents=True)
        missing_target = tmp_path / "gone-skill"
        (profile.paths.skill_files / "my-skill").symlink_to(missing_target)
        result = SkillSymlinkCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True
        assert "my-skill" in result.detail

    def test_fails_when_skill_md_missing(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.skill_files.mkdir(parents=True)
        real = tmp_path / "real-skill-empty"
        real.mkdir()
        (profile.paths.skill_files / "my-skill").symlink_to(real)
        result = SkillSymlinkCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "SKILL.md" in result.detail

    def test_does_not_look_at_general_directory(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.skill_files.mkdir(parents=True)
        (profile.paths.skill_files / "copied-skill").mkdir()
        result = SkillSymlinkCheck().run(PreflightContext(profile=profile))
        assert result.ok is True




class TestCodexConfigLoadCheck:
    def test_passes_without_codex_engine(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = CodexConfigLoadCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_passes_when_codex_home_not_separated(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path,
            primary_engine={"type": "codex", "binary": "codex", "model": "m"},
        )
        result = CodexConfigLoadCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_missing_config_file_fails(self, tmp_path: Path) -> None:
        home = tmp_path / "codex-home"
        home.mkdir()
        profile = make_profile(
            tmp_path,
            primary_engine={
                "type": "codex", "binary": "codex", "model": "m", "home_dir": str(home),
            },
        )
        result = CodexConfigLoadCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True
        assert "config.toml" in result.detail

    def test_if_the_binary_is_not_found_it_fails(self, tmp_path: Path) -> None:
        home = tmp_path / "codex-home"
        home.mkdir()
        (home / "config.toml").write_text("", encoding="utf-8")
        profile = make_profile(
            tmp_path,
            primary_engine={
                "type": "codex", "binary": str(tmp_path / "no_such_codex"),
                "model": "m", "home_dir": str(home),
            },
        )
        result = CodexConfigLoadCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "실행 파일" in result.detail

    @pytest.mark.slow
    def test_passes_when_execution_succeeds(self, tmp_path: Path) -> None:
        home = tmp_path / "codex-home"
        home.mkdir()
        (home / "config.toml").write_text("", encoding="utf-8")
        binary = tmp_path / "fake_codex_ok"
        make_executable(binary, "#!/bin/sh\necho '[]'\nexit 0\n")
        profile = make_profile(
            tmp_path,
            primary_engine={
                "type": "codex", "binary": str(binary), "model": "m", "home_dir": str(home),
            },
        )
        result = CodexConfigLoadCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    @pytest.mark.slow
    def test_fails_with_tail_when_execution_fails(self, tmp_path: Path) -> None:
        home = tmp_path / "codex-home"
        home.mkdir()
        (home / "config.toml").write_text("", encoding="utf-8")
        binary = tmp_path / "fake_codex_fail"
        make_executable(binary, "#!/bin/sh\necho '이상한 서버' 1>&2\nexit 1\n")
        profile = make_profile(
            tmp_path,
            primary_engine={
                "type": "codex", "binary": str(binary), "model": "m", "home_dir": str(home),
            },
        )
        result = CodexConfigLoadCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "이상한 서버" in result.detail

    def test_fails_when_timed_out(self, tmp_path: Path) -> None:
        home = tmp_path / "codex-home"
        home.mkdir()
        (home / "config.toml").write_text("", encoding="utf-8")
        binary = tmp_path / "fake_codex_slow"
        make_executable(binary, "#!/bin/sh\nsleep 5\n")
        profile = make_profile(
            tmp_path,
            primary_engine={
                "type": "codex", "binary": str(binary), "model": "m", "home_dir": str(home),
            },
        )
        result = CodexConfigLoadCheck(timeout=0.2).run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "timed_out" in result.detail

    def test_secondary_engine_is_also_viewed(self, tmp_path: Path) -> None:
        home = tmp_path / "codex-home"
        home.mkdir()
        profile = make_profile(
            tmp_path,
            fallback_engine={
                "type": "codex", "binary": "codex", "model": "m", "home_dir": str(home),
            },
        )
        result = CodexConfigLoadCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "config.toml" in result.detail




class TestMcpScriptOwnershipCheck:
    def test_without_a_local_script_it_passes(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = McpScriptOwnershipCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_nothing_to_compare_when_source_unknown(self, tmp_path: Path) -> None:
        script = tmp_path / "server.py"
        script.write_text("print('hi')", encoding="utf-8")
        profile = make_profile(tmp_path, mcp_servers={"서버": {"command": str(script)}})
        result = McpScriptOwnershipCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def _write_profiles(self, tmp_path: Path, script_text: str) -> Profile:
        script = tmp_path / "server.py"
        script.write_text(script_text, encoding="utf-8")
        other = {
            "name": "other-bot",
            "primary_engine": {"type": "claude", "binary": "claude", "model": "m"},
            "owner_user_id": "U2",
            "troubleshoot_channel": "C2",
            "state_dir": str(tmp_path / ".other-bot"),
        }
        (tmp_path / "other-bot.json").write_text(json.dumps(other), encoding="utf-8")
        mine = {
            "name": "example",
            "primary_engine": {"type": "claude", "binary": "claude", "model": "m"},
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / ".example"),
            "mcp_servers": {"서버": {"command": str(script)}},
        }
        (tmp_path / "example.json").write_text(json.dumps(mine), encoding="utf-8")
        return Profile.load("example", [tmp_path])

    def test_referencing_another_bots_state_path_fails(self, tmp_path: Path) -> None:
        profile = self._write_profiles(
            tmp_path, "STATE = '/wherever/.other-bot/token.json'\n"
        )
        result = McpScriptOwnershipCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True
        assert "other-bot" in result.detail

    def test_passes_when_referring_only_to_own_path(self, tmp_path: Path) -> None:
        profile = self._write_profiles(tmp_path, "STATE = '/wherever/.example/token.json'\n")
        result = McpScriptOwnershipCheck().run(PreflightContext(profile=profile))
        assert result.ok is True




class TestPromptToolConsistencyCheck:
    def test_absent_promise_table_passes(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = PromptToolConsistencyCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_passes_when_there_is_no_prompt_slot(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        check = PromptToolConsistencyCheck(
            promises={"웹 검색": ("WebSearch",)}, base_tools=("Read",)
        )
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_promised_tool_missing_from_common_list_fails(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.prompts.mkdir(parents=True)
        (profile.paths.prompts / "persona.md").write_text(
            "이 봇은 웹 검색을 수행한다.", encoding="utf-8"
        )
        check = PromptToolConsistencyCheck(
            promises={"웹 검색": ("WebSearch",)}, base_tools=("Read",)
        )
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True
        assert "WebSearch" in result.detail
        assert "persona.md" in result.detail

    def test_promised_tool_in_common_list_passes(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.prompts.mkdir(parents=True)
        (profile.paths.prompts / "persona.md").write_text(
            "이 봇은 웹 검색을 수행한다.", encoding="utf-8"
        )
        check = PromptToolConsistencyCheck(
            promises={"웹 검색": ("WebSearch",)}, base_tools=("Read", "WebSearch")
        )
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_passes_if_there_is_no_word(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.prompts.mkdir(parents=True)
        (profile.paths.prompts / "persona.md").write_text("평범한 안내문", encoding="utf-8")
        check = PromptToolConsistencyCheck(
            promises={"웹 검색": ("WebSearch",)}, base_tools=()
        )
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True




class TestDuplicateMcpSystemCheck:
    def test_passes_without_group_config(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path, mcp_servers={"jira": {"command": "a"}, "atlassian": {"command": "b"}}
        )
        result = DuplicateMcpSystemCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_two_servers_pointing_at_same_system_fail(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path, mcp_servers={"jira": {"command": "a"}, "atlassian": {"command": "b"}}
        )
        check = DuplicateMcpSystemCheck(groups={"jira": ("jira", "atlassian")})
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True
        assert "jira" in result.detail
        assert "atlassian" in result.detail

    def test_passes_when_there_is_only_one(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path, mcp_servers={"jira": {"command": "a"}})
        check = DuplicateMcpSystemCheck(groups={"jira": ("jira", "atlassian")})
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_disabled_servers_are_not_counted(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path,
            mcp_servers={
                "jira": {"command": "a"},
                "atlassian": {"command": "b", "disabled": True},
            },
        )
        check = DuplicateMcpSystemCheck(groups={"jira": ("jira", "atlassian")})
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True




class TestFullDiskAccessCheck:
    def test_non_macos_passes_as_not_applicable(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        check = FullDiskAccessCheck(platform_name="linux", binary=tmp_path / "python")
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True
        assert result.fatal is False

    def test_unreadable_tcc_db_warns_no_permission(self, tmp_path: Path) -> None:
        tcc = tmp_path / "TCC.db"
        tcc.write_text("x", encoding="utf-8")
        tcc.chmod(0o000)
        try:
            profile = make_profile(tmp_path)
            check = FullDiskAccessCheck(
                platform_name="darwin", binary=tmp_path / "python", tcc_db=tcc
            )
            result = check.run(PreflightContext(profile=profile))
        finally:
            tcc.chmod(0o600)
        assert result.ok is False
        assert result.fatal is False
        assert "전체 디스크 접근" in result.detail

    def test_readable_tcc_db_passes(self, tmp_path: Path) -> None:
        tcc = tmp_path / "TCC.db"
        tcc.write_bytes(b"0123456789abcdef")
        profile = make_profile(tmp_path)
        check = FullDiskAccessCheck(platform_name="darwin", binary=tmp_path / "python", tcc_db=tcc)
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True
        assert "있음" in result.detail

    def test_missing_tcc_db_passes_as_undeterminable(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        check = FullDiskAccessCheck(
            platform_name="darwin", binary=tmp_path / "python", tcc_db=tmp_path / "no-such-tcc"
        )
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True
        assert "판정 불가" in result.detail

    def test_it_notifies_when_the_binary_path_changes(self, tmp_path: Path) -> None:
        tcc = tmp_path / "TCC.db"
        tcc.write_bytes(b"0123456789abcdef")
        profile = make_profile(tmp_path)
        rec = profile.state_dir / "fda_binary.json"
        rec.parent.mkdir(parents=True, exist_ok=True)
        rec.write_text(
            json.dumps({"path": str(tmp_path / "old_python"), "fda": True, "checked": "x"}),
            encoding="utf-8",
        )
        check = FullDiskAccessCheck(platform_name="darwin", binary=tmp_path / "new_python", tcc_db=tcc)
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "바뀌었다" in result.detail

    def test_leaves_record_file(self, tmp_path: Path) -> None:
        tcc = tmp_path / "TCC.db"
        tcc.write_bytes(b"0123456789abcdef")
        profile = make_profile(tmp_path)
        check = FullDiskAccessCheck(platform_name="darwin", binary=tmp_path / "python", tcc_db=tcc)
        check.run(PreflightContext(profile=profile))
        rec = profile.state_dir / "fda_binary.json"
        assert rec.is_file()
        data = json.loads(rec.read_text(encoding="utf-8"))
        assert data["path"] == str(tmp_path / "python")




class TestScriptCapabilityGradeCheck:
    def test_passes_without_config(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = ScriptCapabilityGradeCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_fails_if_there_is_no_registry(self, tmp_path: Path) -> None:
        scripts_dir = tmp_path / "scripts"
        scripts_dir.mkdir()
        profile = make_profile(tmp_path)
        check = ScriptCapabilityGradeCheck(
            scripts_dir=scripts_dir, capabilities_file=tmp_path / "capabilities.json"
        )
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True

    def test_finds_scripts_without_a_grade(self, tmp_path: Path) -> None:
        scripts_dir = tmp_path / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "deploy.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        caps_file = tmp_path / "capabilities.json"
        caps_file.write_text(json.dumps({"capabilities": {}}), encoding="utf-8")
        profile = make_profile(tmp_path)
        check = ScriptCapabilityGradeCheck(scripts_dir=scripts_dir, capabilities_file=caps_file)
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "deploy.sh" in result.detail

    def test_invalid_grade_fails(self, tmp_path: Path) -> None:
        scripts_dir = tmp_path / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "deploy.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        caps_file = tmp_path / "capabilities.json"
        caps_file.write_text(
            json.dumps({"capabilities": {"deploy.sh": {"tier": "엉뚱"}}}), encoding="utf-8"
        )
        profile = make_profile(tmp_path)
        check = ScriptCapabilityGradeCheck(scripts_dir=scripts_dir, capabilities_file=caps_file)
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "엉뚱" in result.detail

    def test_it_passes_when_all_grades_match(self, tmp_path: Path) -> None:
        scripts_dir = tmp_path / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "deploy.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        caps_file = tmp_path / "capabilities.json"
        caps_file.write_text(
            json.dumps({"capabilities": {"deploy.sh": {"tier": "owner"}}}), encoding="utf-8"
        )
        profile = make_profile(tmp_path)
        check = ScriptCapabilityGradeCheck(scripts_dir=scripts_dir, capabilities_file=caps_file)
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_unless_externally_listed_must_be_in_slot(self, tmp_path: Path) -> None:
        scripts_dir = tmp_path / "scripts"
        scripts_dir.mkdir()
        caps_file = tmp_path / "capabilities.json"
        caps_file.write_text(
            json.dumps({"capabilities": {"ghost.sh": {"tier": "all"}}}), encoding="utf-8"
        )
        profile = make_profile(tmp_path)
        check = ScriptCapabilityGradeCheck(scripts_dir=scripts_dir, capabilities_file=caps_file)
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "ghost.sh" in result.detail

    def test_external_listing_skips_slot_check(self, tmp_path: Path) -> None:
        scripts_dir = tmp_path / "scripts"
        scripts_dir.mkdir()
        caps_file = tmp_path / "capabilities.json"
        caps_file.write_text(
            json.dumps(
                {"capabilities": {"git": {"tier": "all", "external": True}}}
            ),
            encoding="utf-8",
        )
        profile = make_profile(tmp_path)
        check = ScriptCapabilityGradeCheck(scripts_dir=scripts_dir, capabilities_file=caps_file)
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True




class TestSlackApiRegistrationCheck:
    def test_passes_without_config(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = SlackApiRegistrationCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_fails_if_there_is_no_registry(self, tmp_path: Path) -> None:
        src = tmp_path / "caller.py"
        src.write_text('api_call("chat.update")\n', encoding="utf-8")
        profile = make_profile(tmp_path)
        check = SlackApiRegistrationCheck(
            source_files=[src], registry_file=tmp_path / "slack_api_methods.json"
        )
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True

    def test_an_unregistered_api_call_fails(self, tmp_path: Path) -> None:
        src = tmp_path / "caller.py"
        src.write_text('api_call("chat.update")\n', encoding="utf-8")
        reg = tmp_path / "slack_api_methods.json"
        reg.write_text(json.dumps({}), encoding="utf-8")
        profile = make_profile(tmp_path)
        check = SlackApiRegistrationCheck(source_files=[src], registry_file=reg)
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "chat.update" in result.detail

    def test_api_call_decided_not_to_be_used_fails(self, tmp_path: Path) -> None:
        src = tmp_path / "caller.py"
        src.write_text('api_call("channels.delete")\n', encoding="utf-8")
        reg = tmp_path / "slack_api_methods.json"
        reg.write_text(
            json.dumps({"_banned": {"channels.delete": {"이유": "위험"}}}), encoding="utf-8"
        )
        profile = make_profile(tmp_path)
        check = SlackApiRegistrationCheck(source_files=[src], registry_file=reg)
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "channels.delete" in result.detail
        assert "위험" in result.detail

    def test_it_fails_when_the_document_or_the_measurement_is_empty(self, tmp_path: Path) -> None:
        reg = tmp_path / "slack_api_methods.json"
        reg.write_text(
            json.dumps({"chat.update": {"doc": "", "verified": ""}}), encoding="utf-8"
        )
        profile = make_profile(tmp_path)
        check = SlackApiRegistrationCheck(source_files=[], registry_file=reg)
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "chat.update" in result.detail

    def test_a_listed_and_documented_call_passes(self, tmp_path: Path) -> None:
        src = tmp_path / "caller.py"
        src.write_text('api_call("chat.update")\n', encoding="utf-8")
        reg = tmp_path / "slack_api_methods.json"
        reg.write_text(
            json.dumps(
                {"chat.update": {"doc": "https://api.slack.com/methods/chat.update",
                                  "verified": "2026-01-01"}}
            ),
            encoding="utf-8",
        )
        profile = make_profile(tmp_path)
        check = SlackApiRegistrationCheck(source_files=[src], registry_file=reg)
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True




class TestPreflightSuiteExtension:
    def test_standard_check_list_contains_all_9_kinds(self) -> None:
        names = {c.name for c in PreflightSuite().checks}
        for cls in (
            PluginAstCheck,
            SkillSymlinkCheck,
            CodexConfigLoadCheck,
            McpScriptOwnershipCheck,
            FullDiskAccessCheck,
            PromptToolConsistencyCheck,
            DuplicateMcpSystemCheck,
            ScriptCapabilityGradeCheck,
            SlackApiRegistrationCheck,
        ):
            assert cls.name in names, cls.name

    def test_compile_check_is_in_standard_list_and_runs_before_name_check(self) -> None:
        names = [c.name for c in PreflightSuite().checks]
        assert CompileCheck.name in names
        assert names.index(CompileCheck.name) < names.index(PluginAstCheck.name)

    def test_the_injected_argument_is_reflected_in_the_actual_check(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path, mcp_servers={"jira": {"command": "a"}, "atlassian": {"command": "b"}}
        )
        report = PreflightSuite(
            duplicate_mcp_groups={"jira": ("jira", "atlassian")}
        ).run(profile)
        assert any("jira" in r.detail and "atlassian" in r.detail for r in report.results)
