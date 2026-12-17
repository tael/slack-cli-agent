"""Skills shipped in the package reach every bot through its skill directory."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from slack_cli_agent.config.paths import StatePaths
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import EngineRequest
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.shared_skills import (
    AGENTS_SKILLS_RELATIVE,
    SHARED_SKILLS_DIR,
    ensure_agents_skills_link,
    link_shared_skills,
    shared_skill_names,
)
from slack_cli_agent.guard.plan_steps import scan_skills
from slack_cli_agent.preflight.check import PreflightContext
from slack_cli_agent.preflight.integration_checks import SkillSymlinkCheck

SHIPPED = ("block-kit", "slack-read", "slack-upload")


def _source(tmp_path: Path, *names: str) -> Path:
    source = tmp_path / "source"
    for name in names:
        (source / name).mkdir(parents=True)
        (source / name / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {name} desc\n---\n", encoding="utf-8"
        )
    return source


def _profile(tmp_path: Path, engine_type: str) -> Profile:
    binary = {"claude": "/usr/bin/claude", "codex": "codex", "gemini": "agy"}[engine_type]
    return Profile.from_dict({
        "name": "bot_a",
        "state_dir": str(tmp_path / "state"),
        "primary_engine": {"type": engine_type, "binary": binary, "model": "test-model"},
        "owner_user_id": "U-OWNER",
        "troubleshoot_channel": "C-TROUBLE",
    })


def _request(workdir: Path) -> EngineRequest:
    return EngineRequest(
        prompt="p", system_prompt="s",
        session_id="11111111-1111-1111-1111-111111111111",
        resume=False, model="test-model", effort="medium", workdir=workdir,
    )


class TestShippedSkills:
    def test_package_ships_the_shared_skills(self) -> None:
        assert set(SHIPPED) <= set(shared_skill_names())

    def test_shipped_skill_names_are_ascii(self) -> None:
        for path in SHARED_SKILLS_DIR.rglob("*"):
            assert path.name.isascii(), path


class TestLinkSharedSkills:
    def test_creates_one_link_per_skill_in_an_empty_state(self, tmp_path: Path) -> None:
        paths = StatePaths(tmp_path / "state")
        source = _source(tmp_path, "alpha", "beta")
        link_shared_skills(paths, source)
        for name in ("alpha", "beta"):
            link = paths.skill_files / name
            assert link.is_symlink()
            assert link.resolve() == (source / name).resolve()

    def test_a_real_directory_of_the_same_name_is_kept(self, tmp_path: Path) -> None:
        paths = StatePaths(tmp_path / "state")
        own = paths.skill_files / "alpha"
        own.mkdir(parents=True)
        (own / "SKILL.md").write_text("own copy", encoding="utf-8")
        link_shared_skills(paths, _source(tmp_path, "alpha", "beta"))
        assert not own.is_symlink()
        assert (own / "SKILL.md").read_text(encoding="utf-8") == "own copy"
        assert (paths.skill_files / "beta").is_symlink()

    def test_a_link_to_another_target_is_replaced(self, tmp_path: Path) -> None:
        paths = StatePaths(tmp_path / "state")
        old = tmp_path / "old" / "alpha"
        old.mkdir(parents=True)
        paths.skill_files.mkdir(parents=True)
        (paths.skill_files / "alpha").symlink_to(old, target_is_directory=True)
        source = _source(tmp_path, "alpha")
        link_shared_skills(paths, source)
        assert (paths.skill_files / "alpha").resolve() == (source / "alpha").resolve()

    def test_a_second_run_changes_nothing(self, tmp_path: Path) -> None:
        paths = StatePaths(tmp_path / "state")
        source = _source(tmp_path, "alpha")
        link_shared_skills(paths, source)
        before = os.lstat(paths.skill_files / "alpha").st_ino
        link_shared_skills(paths, source)
        assert os.lstat(paths.skill_files / "alpha").st_ino == before

    def test_scan_skills_returns_the_linked_skills(self, tmp_path: Path) -> None:
        paths = StatePaths(tmp_path / "state")
        link_shared_skills(paths, _source(tmp_path, "alpha", "beta"))
        assert [s["name"] for s in scan_skills(paths.skill_files)] == ["alpha", "beta"]

    def test_scan_skills_returns_the_shipped_skills(self, tmp_path: Path) -> None:
        paths = StatePaths(tmp_path / "state")
        link_shared_skills(paths)
        assert set(SHIPPED) <= {s["name"] for s in scan_skills(paths.skill_files)}

    def test_preflight_symlink_check_passes(self, tmp_path: Path) -> None:
        profile = _profile(tmp_path, "claude")
        link_shared_skills(profile.paths)
        result = SkillSymlinkCheck().run(PreflightContext(profile=profile))
        assert result.ok is True
        assert "통과" in result.detail


class TestAgentsSkillsLink:
    def test_links_workdir_to_skill_files(self, tmp_path: Path) -> None:
        skill_files = tmp_path / "state" / "skills" / "installed"
        skill_files.mkdir(parents=True)
        workdir = tmp_path / "work"
        ensure_agents_skills_link(workdir, skill_files)
        assert (workdir / AGENTS_SKILLS_RELATIVE).resolve() == skill_files.resolve()

    def test_a_real_directory_is_kept(self, tmp_path: Path) -> None:
        skill_files = tmp_path / "installed"
        skill_files.mkdir()
        workdir = tmp_path / "work"
        real = workdir / AGENTS_SKILLS_RELATIVE
        real.mkdir(parents=True)
        (real / "mine").write_text("x", encoding="utf-8")
        ensure_agents_skills_link(workdir, skill_files)
        assert not real.is_symlink()
        assert (real / "mine").read_text(encoding="utf-8") == "x"


@pytest.mark.parametrize(("engine_type", "engine_class"), [("codex", CodexEngine), ("gemini", GeminiEngine)])
class TestEnginesExposeSkillsToTheWorkdir:
    def test_prepare_links_workdir_to_skill_files(
        self, tmp_path: Path, engine_type: str, engine_class: type
    ) -> None:
        profile = _profile(tmp_path, engine_type)
        workdir = tmp_path / "work"
        engine_class(profile, RuntimeSettings()).prepare(_request(workdir))
        assert (workdir / AGENTS_SKILLS_RELATIVE).resolve() == profile.paths.skill_files.resolve()

    def test_prepare_keeps_a_real_agents_skills_directory(
        self, tmp_path: Path, engine_type: str, engine_class: type
    ) -> None:
        profile = _profile(tmp_path, engine_type)
        workdir = tmp_path / "work"
        real = workdir / AGENTS_SKILLS_RELATIVE
        real.mkdir(parents=True)
        engine_class(profile, RuntimeSettings()).prepare(_request(workdir))
        assert not real.is_symlink()


def test_claude_prepare_links_shared_skills(tmp_path: Path) -> None:
    profile = _profile(tmp_path, "claude")
    ClaudeEngine(profile, RuntimeSettings()).prepare(_request(tmp_path / "work"))
    assert (profile.paths.skill_files / "block-kit" / "SKILL.md").is_file()
    plugin_skill = profile.paths.skills / ClaudeEngine.SKILL_PLUGIN_DIR / "skills" / "slack-upload" / "SKILL.md"
    assert plugin_skill.is_file()


class TestSlackUploadScript:
    SCRIPT = SHARED_SKILLS_DIR / "slack-upload" / "scripts" / "slackupload.py"

    def _run(self, state_dir: Path | None, target: Path) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k != "SCA_STATE_DIR"}
        if state_dir is not None:
            env["SCA_STATE_DIR"] = str(state_dir)
        return subprocess.run(
            [sys.executable, "-I", str(self.SCRIPT), str(target), "--check"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )

    def test_missing_credentials_names_the_path(self, tmp_path: Path) -> None:
        target = tmp_path / "f.txt"
        target.write_text("x", encoding="utf-8")
        result = self._run(tmp_path / "state", target)
        assert result.returncode != 0
        assert str(tmp_path / "state" / "credentials.json") in result.stderr

    def test_credentials_without_bot_token_is_refused(self, tmp_path: Path) -> None:
        state = tmp_path / "state"
        state.mkdir()
        (state / "credentials.json").write_text(json.dumps({"app_token": "x"}), encoding="utf-8")
        target = tmp_path / "f.txt"
        target.write_text("x", encoding="utf-8")
        result = self._run(state, target)
        assert result.returncode != 0
        assert "bot_token" in result.stderr

    def test_missing_state_dir_variable_is_refused(self, tmp_path: Path) -> None:
        target = tmp_path / "f.txt"
        target.write_text("x", encoding="utf-8")
        result = self._run(None, target)
        assert result.returncode != 0
        assert "SCA_STATE_DIR" in result.stderr


def test_skill_texts_carry_no_bot_specific_values() -> None:
    forbidden = ("/root/", ".shinji", ".asuka", "taelkim", "sips", "tael 슬랙", "부릉")
    for path in SHARED_SKILLS_DIR.rglob("*"):
        if path.is_file() and "official" not in path.parts and path.suffix in {".md", ".py", ".json"}:
            text = path.read_text(encoding="utf-8")
            for word in forbidden:
                assert word not in text, f"{path}: {word}"
