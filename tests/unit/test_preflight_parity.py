"""Expanded startup checks. Nine checks ported to match the observed behavior
(including failure wording) of Mametchi's check.py.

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
from slack_cli_agent.preflight.checks import (
    CodexConfigLoadCheck,
    CompileCheck,
    DuplicateMcpSystemCheck,
    FullDiskAccessCheck,
    McpScriptOwnershipCheck,
    PluginAstCheck,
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

    def test_플러그인이_없으면_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = PluginAstCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_미정의_이름이_있으면_실패한다(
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

    def test_정의된_이름만_쓰면_통과한다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._install_module(
            tmp_path, monkeypatch, "clean_plugin_mod",
            "import os\n\n\ndef handler(x):\n    y = x + 1\n    return os.path.join(str(y), '.')\n",
        )
        profile = make_profile(tmp_path, plugins=["clean_plugin_mod"])
        result = PluginAstCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_모듈을_못_찾으면_건너뛴다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path, plugins=["없는모듈_zzz_plugin"])
        result = PluginAstCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_콜론으로_클래스를_붙인_경로도_모듈만_본다(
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

    def test_플러그인이_없으면_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = CompileCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_구문_오류가_있으면_fatal_실패한다(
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

    def test_정상_구문이면_미정의_이름이_있어도_통과한다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._install_module(
            tmp_path, monkeypatch, "names_only_plugin_mod",
            "def handler():\n    return 어딘가에도_없는_이름\n",
        )
        profile = make_profile(tmp_path, plugins=["names_only_plugin_mod"])
        result = CompileCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_모듈을_못_찾으면_건너뛴다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path, plugins=["없는모듈_zzz_compile"])
        result = CompileCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_콜론으로_클래스를_붙인_경로도_모듈만_본다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._install_module(
            tmp_path, monkeypatch, "colon_compile_plugin_mod",
            "class Plugin:\n    pass\n",
        )
        profile = make_profile(tmp_path, plugins=["colon_compile_plugin_mod:Plugin"])
        result = CompileCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_PluginAstCheck가_삼키는_구문오류를_잡는다(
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
    def test_스킬_자리가_없으면_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = SkillSymlinkCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_심링크가_없으면_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.skill_files.mkdir(parents=True)
        result = SkillSymlinkCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_정상_심링크는_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.skill_files.mkdir(parents=True)
        real = tmp_path / "real-skill"
        real.mkdir()
        (real / "SKILL.md").write_text("내용", encoding="utf-8")
        (profile.paths.skill_files / "my-skill").symlink_to(real)
        result = SkillSymlinkCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_깨진_심링크는_실패한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.skill_files.mkdir(parents=True)
        missing_target = tmp_path / "gone-skill"
        (profile.paths.skill_files / "my-skill").symlink_to(missing_target)
        result = SkillSymlinkCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True
        assert "my-skill" in result.detail

    def test_SKILL_MD가_없으면_실패한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.skill_files.mkdir(parents=True)
        real = tmp_path / "real-skill-empty"
        real.mkdir()
        (profile.paths.skill_files / "my-skill").symlink_to(real)
        result = SkillSymlinkCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "SKILL.md" in result.detail

    def test_일반_디렉터리는_보지_않는다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.skill_files.mkdir(parents=True)
        (profile.paths.skill_files / "copied-skill").mkdir()
        result = SkillSymlinkCheck().run(PreflightContext(profile=profile))
        assert result.ok is True




class TestCodexConfigLoadCheck:
    def test_codex_엔진이_없으면_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = CodexConfigLoadCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_codex_홈을_안_가르면_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path,
            primary_engine={"type": "codex", "binary": "codex", "model": "m"},
        )
        result = CodexConfigLoadCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_설정_파일이_없으면_실패한다(self, tmp_path: Path) -> None:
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

    def test_바이너리를_못_찾으면_실패한다(self, tmp_path: Path) -> None:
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

    def test_실행이_성공하면_통과한다(self, tmp_path: Path) -> None:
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

    def test_실행이_실패하면_꼬리를_담아_실패한다(self, tmp_path: Path) -> None:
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

    def test_시간_초과면_실패한다(self, tmp_path: Path) -> None:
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
        assert "시간" in result.detail

    def test_2차_엔진도_본다(self, tmp_path: Path) -> None:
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
    def test_로컬_스크립트가_없으면_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = McpScriptOwnershipCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_원본을_모르면_비교할_것이_없다(self, tmp_path: Path) -> None:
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

    def test_다른_봇의_상태경로를_참조하면_실패한다(self, tmp_path: Path) -> None:
        profile = self._write_profiles(
            tmp_path, "STATE = '/wherever/.other-bot/token.json'\n"
        )
        result = McpScriptOwnershipCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True
        assert "other-bot" in result.detail

    def test_자기_자신의_경로만_참조하면_통과한다(self, tmp_path: Path) -> None:
        profile = self._write_profiles(tmp_path, "STATE = '/wherever/.example/token.json'\n")
        result = McpScriptOwnershipCheck().run(PreflightContext(profile=profile))
        assert result.ok is True




class TestPromptToolConsistencyCheck:
    def test_약속표가_없으면_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = PromptToolConsistencyCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_프롬프트_자리가_없으면_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        check = PromptToolConsistencyCheck(
            promises={"웹 검색": ("WebSearch",)}, base_tools=("Read",)
        )
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_약속한_도구가_공통목록에_없으면_실패한다(self, tmp_path: Path) -> None:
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

    def test_약속한_도구가_공통목록에_있으면_통과한다(self, tmp_path: Path) -> None:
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

    def test_낱말이_없으면_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.prompts.mkdir(parents=True)
        (profile.paths.prompts / "persona.md").write_text("평범한 안내문", encoding="utf-8")
        check = PromptToolConsistencyCheck(
            promises={"웹 검색": ("WebSearch",)}, base_tools=()
        )
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True




class TestDuplicateMcpSystemCheck:
    def test_그룹_설정이_없으면_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path, mcp_servers={"jira": {"command": "a"}, "atlassian": {"command": "b"}}
        )
        result = DuplicateMcpSystemCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_같은_시스템을_가리키는_서버가_둘이면_실패한다(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path, mcp_servers={"jira": {"command": "a"}, "atlassian": {"command": "b"}}
        )
        check = DuplicateMcpSystemCheck(groups={"jira": ("jira", "atlassian")})
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True
        assert "jira" in result.detail
        assert "atlassian" in result.detail

    def test_하나만_있으면_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path, mcp_servers={"jira": {"command": "a"}})
        check = DuplicateMcpSystemCheck(groups={"jira": ("jira", "atlassian")})
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_꺼둔_서버는_세지_않는다(self, tmp_path: Path) -> None:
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
    def test_macOS가_아니면_해당없음으로_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        check = FullDiskAccessCheck(platform_name="linux", binary=tmp_path / "python")
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True
        assert result.fatal is False

    def test_TCC_DB를_못_읽으면_권한없음을_경고한다(self, tmp_path: Path) -> None:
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

    def test_TCC_DB를_읽을_수_있으면_통과한다(self, tmp_path: Path) -> None:
        tcc = tmp_path / "TCC.db"
        tcc.write_bytes(b"0123456789abcdef")
        profile = make_profile(tmp_path)
        check = FullDiskAccessCheck(platform_name="darwin", binary=tmp_path / "python", tcc_db=tcc)
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True
        assert "있음" in result.detail

    def test_TCC_DB_자체가_없으면_판정불가로_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        check = FullDiskAccessCheck(
            platform_name="darwin", binary=tmp_path / "python", tcc_db=tmp_path / "no-such-tcc"
        )
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True
        assert "판정 불가" in result.detail

    def test_바이너리_경로가_바뀌면_알린다(self, tmp_path: Path) -> None:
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

    def test_기록_파일을_남긴다(self, tmp_path: Path) -> None:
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
    def test_설정이_없으면_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = ScriptCapabilityGradeCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_등록부가_없으면_실패한다(self, tmp_path: Path) -> None:
        scripts_dir = tmp_path / "scripts"
        scripts_dir.mkdir()
        profile = make_profile(tmp_path)
        check = ScriptCapabilityGradeCheck(
            scripts_dir=scripts_dir, capabilities_file=tmp_path / "capabilities.json"
        )
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True

    def test_등급_없는_스크립트를_찾아낸다(self, tmp_path: Path) -> None:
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

    def test_잘못된_등급은_실패한다(self, tmp_path: Path) -> None:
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

    def test_모두_등급이_맞으면_통과한다(self, tmp_path: Path) -> None:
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

    def test_외부_등재가_아니면_자리에_있어야_한다(self, tmp_path: Path) -> None:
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

    def test_외부_등재는_자리_확인을_건너뛴다(self, tmp_path: Path) -> None:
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
    def test_설정이_없으면_통과한다(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        result = SlackApiRegistrationCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_등록부가_없으면_실패한다(self, tmp_path: Path) -> None:
        src = tmp_path / "caller.py"
        src.write_text('api_call("chat.update")\n', encoding="utf-8")
        profile = make_profile(tmp_path)
        check = SlackApiRegistrationCheck(
            source_files=[src], registry_file=tmp_path / "slack_api_methods.json"
        )
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is True

    def test_등록되지_않은_API_호출은_실패한다(self, tmp_path: Path) -> None:
        src = tmp_path / "caller.py"
        src.write_text('api_call("chat.update")\n', encoding="utf-8")
        reg = tmp_path / "slack_api_methods.json"
        reg.write_text(json.dumps({}), encoding="utf-8")
        profile = make_profile(tmp_path)
        check = SlackApiRegistrationCheck(source_files=[src], registry_file=reg)
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "chat.update" in result.detail

    def test_쓰지_않기로_한_API_호출은_실패한다(self, tmp_path: Path) -> None:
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

    def test_문서나_실측이_비면_실패한다(self, tmp_path: Path) -> None:
        reg = tmp_path / "slack_api_methods.json"
        reg.write_text(
            json.dumps({"chat.update": {"doc": "", "verified": ""}}), encoding="utf-8"
        )
        profile = make_profile(tmp_path)
        check = SlackApiRegistrationCheck(source_files=[], registry_file=reg)
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "chat.update" in result.detail

    def test_등재되고_문서화된_호출은_통과한다(self, tmp_path: Path) -> None:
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




class TestPreflightSuite확장:
    def test_표준_점검_목록에_9종이_전부_들어_있다(self) -> None:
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

    def test_컴파일_점검이_표준_목록에_있고_이름검사보다_먼저_돈다(self) -> None:
        names = [c.name for c in PreflightSuite().checks]
        assert CompileCheck.name in names
        assert names.index(CompileCheck.name) < names.index(PluginAstCheck.name)

    def test_주입_인자가_실제_점검에_반영된다(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path, mcp_servers={"jira": {"command": "a"}, "atlassian": {"command": "b"}}
        )
        report = PreflightSuite(
            duplicate_mcp_groups={"jira": ("jira", "atlassian")}
        ).run(profile)
        assert any("jira" in r.detail and "atlassian" in r.detail for r in report.results)
