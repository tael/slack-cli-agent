"""The bot must be able to install its own skills.

Under `--permission-mode dontAsk`, claude refuses Write/Bash on any path containing a
`.claude` component, even with `--add-dir` on its parent, yet skills are discovered at
`<add-dir>/.claude/skills/`. So the write path (skill_files) and the discovery path are
split, with the latter a symlink to the former.
"""

from __future__ import annotations

from pathlib import Path

from slack_cli_agent.config.paths import StatePaths
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import EngineRequest
from slack_cli_agent.engine.claude import ClaudeEngine


def _profile(tmp_path: Path) -> Profile:
    return Profile.from_dict({
        "name": "bot_a",
        "state_dir": str(tmp_path / "state"),
        "primary_engine": {
            "type": "claude", "binary": "/usr/bin/claude", "model": "test-model",
        },
        "owner_user_id": "U-OWNER",
        "troubleshoot_channel": "C-TROUBLE",
    })


def _request(workdir: Path) -> EngineRequest:
    return EngineRequest(
        prompt="p", system_prompt="s",
        session_id="11111111-1111-1111-1111-111111111111",
        resume=False, model="test-model", effort="medium", workdir=workdir,
    )


class TestSkillFilesPath:
    def test_skill_files_has_no_dot_claude_component(self, tmp_path):
        paths = StatePaths(tmp_path / "state")
        assert ".claude" not in paths.skill_files.parts, (
            "스킬을 쓰는 자리에 .claude 가 들어가면 dontAsk 에서 봇이 못 쓴다"
        )
        assert paths.skills in paths.skill_files.parents

    def test_ensure_creates_skill_files(self, tmp_path):
        paths = StatePaths(tmp_path / "state")
        paths.ensure()
        assert paths.skill_files.is_dir()


class TestClaudeSkillDiscovery:
    def test_prepare_links_discovery_path_to_skill_files(self, tmp_path):
        profile = _profile(tmp_path)
        engine = ClaudeEngine(profile, RuntimeSettings())

        engine.prepare(_request(tmp_path / "workdir"))

        link = profile.paths.skills / ".claude" / "skills"
        assert link.is_symlink(), "탐색 경로가 symlink 로 만들어지지 않았다"
        assert link.resolve() == profile.paths.skill_files.resolve()

    def test_prepare_keeps_an_existing_real_directory(self, tmp_path):
        profile = _profile(tmp_path)
        existing = profile.paths.skills / ".claude" / "skills"
        existing.mkdir(parents=True)
        (existing / "keep.md").write_text("남아 있어야 한다", encoding="utf-8")

        ClaudeEngine(profile, RuntimeSettings()).prepare(_request(tmp_path / "workdir"))

        assert (existing / "keep.md").exists(), "이미 있던 스킬 파일을 지웠다"

    def test_command_adds_the_skills_root_after_prepare(self, tmp_path):
        profile = _profile(tmp_path)
        engine = ClaudeEngine(profile, RuntimeSettings())
        request = _request(tmp_path / "workdir")

        engine.prepare(request)
        cmd = engine.build_command(request)

        assert "--add-dir" in cmd
        assert str(profile.paths.skills) in cmd, "스킬 경로가 실행 인자에 없다"


class TestClaudeSkillPlugin:
    """With `--setting-sources ""`, skills under --add-dir are not listed; pass them via --plugin-dir."""

    def test_prepare_makes_plugin_with_skills_link(self, tmp_path):
        profile = _profile(tmp_path)
        profile.paths.ensure()
        engine = ClaudeEngine(profile, RuntimeSettings())
        engine.prepare(_request(tmp_path))
        plugin = profile.paths.skills / "plugin"
        assert (plugin / ".claude-plugin" / "plugin.json").is_file()
        assert (plugin / "skills").resolve() == profile.paths.skill_files.resolve()
        cmd = engine.build_command(_request(tmp_path))
        assert cmd[cmd.index("--plugin-dir") + 1] == str(plugin)

    def test_no_plugin_flag_before_prepare(self, tmp_path):
        engine = ClaudeEngine(_profile(tmp_path), RuntimeSettings())
        assert "--plugin-dir" not in engine.build_command(_request(tmp_path))


class TestSystemPromptSplit:
    def test_split_uses_system_prompt_flag(self, tmp_path):
        on = RuntimeSettings().override({"system_prompt_split": True})
        cmd = ClaudeEngine(_profile(tmp_path), on).build_command(_request(tmp_path))
        assert cmd[cmd.index("--system-prompt") + 1] == "s"
        assert "--append-system-prompt" not in cmd

    def test_split_off_keeps_append(self, tmp_path):
        off = RuntimeSettings().override({"system_prompt_split": False})
        cmd = ClaudeEngine(_profile(tmp_path), off).build_command(_request(tmp_path))
        assert "--append-system-prompt" in cmd and "--system-prompt" not in cmd

    def test_default_uses_system_prompt_flag(self, tmp_path):
        cmd = ClaudeEngine(_profile(tmp_path), RuntimeSettings()).build_command(_request(tmp_path))
        assert "--system-prompt" in cmd and "--append-system-prompt" not in cmd
