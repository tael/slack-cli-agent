"""Where bot memory is written and how engine-side paths link to it.

Claude Code's suggested `~/.claude/projects/<slug>/memory` is rejected under
dontAsk because the path contains `.claude`. So StatePaths.memory is the only
write location, per-workdir engine paths are symlinks to it, and the prompt
(not a persona file) announces the path.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.agent_definition import AgentDefinition
from slack_cli_agent.config.paths import StatePaths, claude_project_slug
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import EngineRequest
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.claude_interactive.transport import transcript_path_for
from slack_cli_agent.engine.transcript import ClaudeTranscriptReader
from slack_cli_agent.prompt.sections import CompositionContext, MemoryPathSection


def _profile(tmp_path: Path, home: Path) -> Profile:
    return Profile.from_dict({
        "name": "bot_a",
        "state_dir": str(tmp_path / "state"),
        "primary_engine": {
            "type": "claude",
            "binary": "/usr/bin/claude",
            "model": "test-model",
            # # HOME_ENV_VAR in ClaudeEnvironmentPolicy is HOME itself, so this is the home the
            # # CLI really uses. The test looks under this home.
            "home_dir": str(home),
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


def _engine(tmp_path: Path, home: Path) -> ClaudeEngine:
    profile = _profile(tmp_path, home)
    return ClaudeEngine(profile, RuntimeSettings())


def _engine_memory(home: Path, workdir: Path) -> Path:
    return home / ".claude" / "projects" / claude_project_slug(workdir) / "memory"


class TestMemoryStatePath:
    def test_memory_has_no_dot_claude_component(self, tmp_path):
        paths = StatePaths(tmp_path / "state")
        assert ".claude" not in paths.memory.parts, (
            "메모리를 쓰는 자리에 .claude 가 들어가면 dontAsk 에서 봇이 못 쓴다"
        )
        assert paths.memory_index == paths.memory / "MEMORY.md"

    def test_ensure_creates_memory(self, tmp_path):
        paths = StatePaths(tmp_path / "state")
        paths.ensure()
        assert paths.memory.is_dir()


class TestClaudeMemoryLink:
    def test_prepare_links_engine_path_to_state_memory(self, tmp_path):
        home = tmp_path / "home"
        engine = _engine(tmp_path, home)
        workdir = tmp_path / "work"
        workdir.mkdir()

        engine.prepare(_request(workdir))

        link = _engine_memory(home, workdir)
        assert link.is_symlink()
        assert link.resolve() == (tmp_path / "state" / "memory").resolve()

    def test_every_workdir_reads_the_same_memory(self, tmp_path):
        home = tmp_path / "home"
        engine = _engine(tmp_path, home)
        first, second = tmp_path / "work", tmp_path / "work" / "notes"
        second.mkdir(parents=True)

        engine.prepare(_request(first))
        engine.prepare(_request(second))
        (tmp_path / "state" / "memory" / "MEMORY.md").write_text("- 색인\n", encoding="utf-8")

        for workdir in (first, second):
            index = _engine_memory(home, workdir) / "MEMORY.md"
            assert index.read_text(encoding="utf-8") == "- 색인\n"

    def test_empty_engine_directory_is_replaced(self, tmp_path):
        home = tmp_path / "home"
        engine = _engine(tmp_path, home)
        workdir = tmp_path / "work"
        workdir.mkdir()
        _engine_memory(home, workdir).mkdir(parents=True)

        engine.prepare(_request(workdir))

        assert _engine_memory(home, workdir).is_symlink()

    def test_directory_with_files_is_left_alone(self, tmp_path):
        home = tmp_path / "home"
        engine = _engine(tmp_path, home)
        workdir = tmp_path / "work"
        workdir.mkdir()
        existing = _engine_memory(home, workdir)
        existing.mkdir(parents=True)
        (existing / "kept.md").write_text("지우면 안 되는 기록\n", encoding="utf-8")

        engine.prepare(_request(workdir))

        assert not existing.is_symlink()
        assert (existing / "kept.md").exists()

    def test_wrong_link_target_is_repointed(self, tmp_path):
        home = tmp_path / "home"
        engine = _engine(tmp_path, home)
        workdir = tmp_path / "work"
        workdir.mkdir()
        other = tmp_path / "other-memory"
        other.mkdir()
        link = _engine_memory(home, workdir)
        link.parent.mkdir(parents=True)
        link.symlink_to(other, target_is_directory=True)

        engine.prepare(_request(workdir))

        assert link.resolve() == (tmp_path / "state" / "memory").resolve()

    def test_a_workdir_with_an_underscore_uses_the_cli_folder_everywhere(self, tmp_path):
        home = tmp_path / "home"
        workdir = tmp_path / "ba_bot.work"
        workdir.mkdir()
        folder = home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(workdir))
        folder.mkdir(parents=True)
        row = {
            "type": "assistant", "timestamp": "2026-01-01T00:00:00Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "답"}]},
        }
        (folder / "s1.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
        engine = _engine(tmp_path, home)
        profile = replace(engine.profile, work_root=workdir)
        probe = AgentDefinition(name="probe", description="d", prompt="<<SESSION_LOG_DIR>>")
        slot = profile._with_slots_filled(probe).prompt

        engine.prepare(_request(workdir))

        assert transcript_path_for({"HOME": str(home)}, str(workdir), "s1") == folder / "s1.jsonl"
        assert len(ClaudeTranscriptReader(workdir, home=home).read("s1")) == 1
        assert (folder / "memory").resolve() == (tmp_path / "state" / "memory").resolve()
        assert slot == f"~/.claude/projects/{folder.name}"

    def test_a_link_under_the_former_folder_name_does_not_block_the_new_one(self, tmp_path):
        home = tmp_path / "home"
        workdir = tmp_path / "ba_bot"
        workdir.mkdir()
        memory = tmp_path / "state" / "memory"
        memory.mkdir(parents=True)
        (memory / "MEMORY.md").write_text("- 색인\n", encoding="utf-8")
        former = home / ".claude" / "projects" / str(workdir).replace("/", "-") / "memory"
        former.parent.mkdir(parents=True)
        former.symlink_to(memory, target_is_directory=True)
        folder = home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(workdir))
        (folder / "memory").mkdir(parents=True)

        _engine(tmp_path, home).prepare(_request(workdir))

        assert (folder / "memory").is_symlink()
        assert (folder / "memory" / "MEMORY.md").read_text(encoding="utf-8") == "- 색인\n"


class TestMemoryPathSection:
    def _ctx(self, trust: TrustLevel, **kw: object) -> CompositionContext:
        principal = Principal(
            user_id="U-OWNER", channel="C1", trust=trust, is_direct_message=False,
        )
        return CompositionContext(principal=principal, **kw)  # type: ignore[arg-type]

    def _section(self, tmp_path: Path) -> MemoryPathSection:
        profile = _profile(tmp_path, tmp_path / "home")
        return MemoryPathSection(replace(profile, source_file=tmp_path / "bot_a.json"))

    def test_owner_turn_is_told_the_writable_path(self, tmp_path):
        section = self._section(tmp_path)
        ctx = self._ctx(TrustLevel.OWNER)
        assert section.applies_to(ctx)
        text = section.render(ctx)
        assert str(tmp_path / "state" / "memory") in text
        assert str(tmp_path / "state" / "memory" / "MEMORY.md") in text
        assert ".claude" in text

    def test_not_shown_to_non_owner(self, tmp_path):
        assert not self._section(tmp_path).applies_to(self._ctx(TrustLevel.GENERAL))

    def test_not_shown_on_aside_turn(self, tmp_path):
        section = self._section(tmp_path)
        assert not section.applies_to(self._ctx(TrustLevel.OWNER, postmortem=True))
