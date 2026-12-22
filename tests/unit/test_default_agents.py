"""Core default subagents and the per-engine advisor setting."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from slack_cli_agent.config.default_agents import default_agents
from slack_cli_agent.config.profile import DEFAULT_ADVISOR_MODEL, Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.base import Engine
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.registry import default_registry
from slack_cli_agent.engine.runner import FallbackEngine
from slack_cli_agent.prompt.library import PromptLibrary

NAMES = {
    "lookup", "analyst", "executor", "handoff", "coder", "vault", "probe", "verifier", "writer", "slack", "advisor",
}


def _engine_block(kind: str, **extra: Any) -> dict[str, Any]:
    return {"type": kind, "binary": f"/usr/bin/{kind}", "model": "m", **extra}


def _profile(primary: str = "claude", fallback: str | None = None, **extra: Any) -> Profile:
    data: dict[str, Any] = {
        "name": "bot",
        "primary_engine": _engine_block(primary, **extra.pop("primary_extra", {})),
        "owner_user_id": "U-OWNER",
        "troubleshoot_channel": "C-T",
        **extra,
    }
    if fallback:
        data["fallback_engine"] = _engine_block(fallback, **extra.pop("fallback_extra", {}))
    return Profile.from_dict(data)


def _takes(profile: Profile) -> bool:
    engine_class = default_registry().engine_class(profile.primary_engine.type)
    assert engine_class is not None
    return engine_class.takes_subagents


def _table(profile: Profile) -> dict[str, Any]:
    return dict(profile.agents_for(profile.primary_engine, engine_takes_subagents=_takes(profile)))


def _advisor(profile: Profile) -> str:
    return profile.primary_engine.advisor_model_for(_takes(profile))


class TestDefaults:
    def test_an_unconfigured_claude_profile_turns_on_the_default_10_workers_and_the_advisor(self) -> None:
        profile = _profile()
        table = _table(profile)
        assert set(table) == NAMES
        assert table["advisor"].model == DEFAULT_ADVISOR_MODEL
        assert table["advisor"].tools == ("Read", "Grep", "Glob", "Bash")
        assert table["verifier"].model == "opus"
        assert table["lookup"].tools == ("Read", "Grep", "Glob", "WebSearch", "WebFetch", "Bash")
        assert all(d.prompt for d in table.values())
        assert _advisor(profile) == DEFAULT_ADVISOR_MODEL

    def test_default_definition_is_read_from_package_asset(self) -> None:
        assert set(default_agents()) == NAMES
        assert (Path(__file__).resolve().parents[2] / "src/slack_cli_agent/assets/agents/advisor.md").is_file()

    def test_sample_profile_worker_instruction_points_to_one_package_asset_only(self) -> None:
        """A second copy under profiles/agents drifts from the shipped one unnoticed."""
        repo = Path(__file__).resolve().parents[2]
        assets = repo / "src/slack_cli_agent/assets/agents"
        copies = sorted((repo / "profiles/agents").glob("*.md"))
        assert copies
        for copy in copies:
            assert copy.is_symlink(), copy.name
            assert copy.resolve() == (assets / copy.name).resolve()

    def test_workers_that_open_skills_point_to_the_skill_tool_base_directory(self) -> None:
        """A brief may tell a worker to glob a skills dir; plugin skills live elsewhere."""
        table = default_agents()
        openers = [n for n, d in table.items() if "Skill 도구로 그 스킬을 먼저 열고" in d.prompt]
        assert {"handoff", "executor"} <= set(openers)
        for name in openers:
            assert "base directory" in table[name].prompt, name
            assert "plugins/synced" in table[name].prompt, name

    def test_profile_agents_item_wins_per_name(self) -> None:
        own = {"description": "내 조회", "prompt": "내 지시", "model": "haiku"}
        table = _table(_profile(agents={"lookup": own, "extra": own}))
        assert table["lookup"].prompt == "내 지시"
        assert table["lookup"].model == "haiku"
        assert set(table) == NAMES | {"extra"}

    def test_null_or_false_turns_off_that_default_worker(self) -> None:
        table = _table(_profile(agents={"coder": None, "vault": False}))
        assert set(table) == NAMES - {"coder", "vault"}

    def test_agents_false_turns_off_whole_default(self) -> None:
        profile = _profile(agents=False)
        assert _table(profile) == {}
        own = {"description": "d", "prompt": "p"}
        assert set(_table(_profile(agents=False))) == set()
        assert set(_table(_profile(agents={"x": own}))) == NAMES | {"x"}

    def test_turning_off_advisor_also_drops_advisor_worker(self) -> None:
        profile = _profile(primary_extra={"advisor": False})
        assert "advisor" not in _table(profile)
        assert _advisor(profile) == ""

    def test_engine_advisor_model_can_be_changed(self) -> None:
        profile = _profile(primary_extra={"advisor": {"model": "claude-x"}})
        assert _table(profile)["advisor"].model == "claude-x"


class TestOtherEngines:
    def test_gemini_primary_turns_off_default_worker_and_advisor_both(self) -> None:
        profile = _profile("gemini")
        assert _table(profile) == {}
        assert _advisor(profile) == ""
        engine = GeminiEngine(profile, RuntimeSettings())
        assert engine.has_subagents() is False
        assert engine.advisor_model() == ""

    def test_codex_also_turned_off(self) -> None:
        engine = CodexEngine(_profile("codex"), RuntimeSettings())
        assert engine.has_subagents() is False
        assert engine.advisor_model() == ""

    def test_can_be_turned_on_in_other_engines_with_engine_block(self) -> None:
        profile = _profile("gemini", primary_extra={"agents_default": True})
        assert set(_table(profile)) == NAMES - {"advisor"}
        profile = _profile("gemini", primary_extra={"agents_default": True, "advisor": {}})
        assert set(_table(profile)) == NAMES

    def test_fallback_engine_follows_the_engine_running_this_turn(self, tmp_path: Path) -> None:
        profile = _profile("gemini", fallback="claude")
        primary = GeminiEngine(profile, RuntimeSettings())
        secondary = ClaudeEngine(profile, RuntimeSettings())
        state = {"switched": False}
        switcher = SimpleNamespace(
            load=lambda: {"x": 1} if state["switched"] else {}, is_approved=lambda: True,
        )
        engine = FallbackEngine(primary, secondary, switcher, runner=None)  # type: ignore[arg-type]
        assert engine.has_subagents() is False
        assert engine.advisor_model() == ""
        state["switched"] = True
        assert engine.has_subagents() is True
        assert engine.advisor_model() == DEFAULT_ADVISOR_MODEL
        assert set(engine.agent_table()) == NAMES

    def test_has_subagents_reads_the_same_table(self) -> None:
        for kind, expected in (("claude", True), ("gemini", False)):
            engine: Engine = (ClaudeEngine if kind == "claude" else GeminiEngine)(
                _profile(kind), RuntimeSettings(),
            )
            assert engine.has_subagents() is expected


class TestAdvisorNote:
    def test_reads_from_the_package_default_location(self, tmp_path: Path) -> None:
        text = PromptLibrary(tmp_path).text("ADVISOR_NOTE")
        assert 'subagent_type="advisor"' in text
        assert "[[ASK]]" in text


class TestStateDirectoryOverride:
    """A bot's own wording for a core default worker lives in its state directory."""

    @staticmethod
    def _bot(tmp_path: Path, **extra: Any) -> Profile:
        return _profile(state_dir=str(tmp_path / "state"), **extra)

    @staticmethod
    def _write(tmp_path: Path, name: str, text: str | bytes) -> Path:
        path = tmp_path / "state" / "agents" / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")
        return path

    def test_a_file_in_the_state_directory_replaces_the_package_prompt(self, tmp_path: Path) -> None:
        path = self._write(tmp_path, "slack", "봇 전용 슬랙 지시\n")
        table = _table(self._bot(tmp_path))
        assert table["slack"].prompt == "봇 전용 슬랙 지시"
        assert table["slack"].prompt_file == path
        assert table["slack"].description == default_agents()["slack"].description
        assert table["probe"].prompt != "봇 전용 슬랙 지시"

    def test_without_a_file_the_package_prompt_is_used_with_the_bots_directories(self, tmp_path: Path) -> None:
        profile = self._bot(tmp_path)
        table = _table(profile)
        assert f"{profile.state_dir}/audit.jsonl" in table["probe"].prompt
        assert [name for name, definition in table.items() if "<<" in definition.prompt] == []

    def test_the_session_log_folder_follows_claude_codes_naming(self) -> None:
        profile = _profile(work_root="/Users/Shared/ba_bot/.work")
        assert "~/.claude/projects/-Users-Shared-ba_bot--work/" in _table(profile)["probe"].prompt

    def test_a_dangling_link_fails_instead_of_falling_back(self, tmp_path: Path) -> None:
        link = tmp_path / "state" / "agents" / "slack.md"
        link.parent.mkdir(parents=True)
        link.symlink_to(tmp_path / "gone.md")
        with pytest.raises(ConfigError, match="읽지 못했다"):
            _table(self._bot(tmp_path))

    def test_slots_in_the_profiles_own_item_are_filled(self, tmp_path: Path) -> None:
        own = {"description": "d", "prompt": "로그 <<STATE_DIR>>/logs"}
        profile = self._bot(tmp_path, agents={"probe": own})
        assert _table(profile)["probe"].prompt == f"로그 {profile.state_dir}/logs"

    def test_a_name_the_profile_defines_does_not_read_the_state_directory_file(self, tmp_path: Path) -> None:
        self._write(tmp_path, "slack", "  ")
        own = {"description": "d", "prompt": "프로필 지시"}
        assert _table(self._bot(tmp_path, agents={"slack": own}))["slack"].prompt == "프로필 지시"

    def test_slots_in_the_state_directory_file_are_filled_too(self, tmp_path: Path) -> None:
        self._write(tmp_path, "vault", "노트 <<DATA_DIR>>/kg")
        profile = self._bot(tmp_path, data_dir=str(tmp_path / "elsewhere"))
        assert _table(profile)["vault"].prompt == f"노트 {tmp_path / 'elsewhere'}/kg"

    def test_filling_one_bots_slots_leaves_the_shared_default_alone(self, tmp_path: Path) -> None:
        _table(self._bot(tmp_path))
        assert "<<STATE_DIR>>" in default_agents()["probe"].prompt

    def test_an_edit_takes_effect_on_the_next_call(self, tmp_path: Path) -> None:
        profile = self._bot(tmp_path)
        self._write(tmp_path, "slack", "첫째")
        assert _table(profile)["slack"].prompt == "첫째"
        self._write(tmp_path, "slack", "둘째")
        assert _table(profile)["slack"].prompt == "둘째"

    def test_a_blank_file_fails_instead_of_falling_back(self, tmp_path: Path) -> None:
        self._write(tmp_path, "slack", "  \n")
        with pytest.raises(ConfigError, match="비어 있다"):
            _table(self._bot(tmp_path))

    def test_an_undecodable_file_fails_instead_of_falling_back(self, tmp_path: Path) -> None:
        self._write(tmp_path, "slack", b"\xff\xfe\x00bad")
        with pytest.raises(ConfigError, match="읽지 못했다"):
            _table(self._bot(tmp_path))

    def test_the_profiles_own_agents_item_still_wins(self, tmp_path: Path) -> None:
        self._write(tmp_path, "slack", "상태 디렉터리 지시")
        own = {"description": "내 슬랙", "prompt": "프로필 지시"}
        assert _table(self._bot(tmp_path, agents={"slack": own}))["slack"].prompt == "프로필 지시"

    def test_a_switched_off_default_stays_off_even_with_a_file(self, tmp_path: Path) -> None:
        self._write(tmp_path, "slack", "상태 디렉터리 지시")
        assert "slack" not in _table(self._bot(tmp_path, agents={"slack": None}))

    def test_a_file_for_a_name_that_is_not_a_default_adds_nothing(self, tmp_path: Path) -> None:
        self._write(tmp_path, "extra", "없는 작업자")
        assert set(_table(self._bot(tmp_path))) == NAMES


BOT_SPECIFIC = (
    "/users/", "vroong", "부릉", "tael", "shinji", "asuka", "oyajichi", "aoi", "langfuse-clickhouse", "jobs/",
)


def test_shipped_worker_prompts_carry_no_single_bots_values() -> None:
    package = Path(__file__).resolve().parents[2] / "src/slack_cli_agent"
    shipped = sorted([*(package / "assets/agents").glob("*.md"), *(package / "assets/prompts").glob("*.md")])
    found = [
        f"{path.name}: {needle}"
        for path in shipped
        for needle in BOT_SPECIFIC
        if needle in path.read_text(encoding="utf-8").lower()
    ]
    assert found == []


def test_shipped_worker_descriptions_carry_no_single_bots_values() -> None:
    found = [
        f"{name}: {needle}"
        for name, definition in default_agents().items()
        for needle in BOT_SPECIFIC
        if needle in definition.description.lower()
    ]
    assert found == []


class TestAgentModels:
    OWN: ClassVar[dict[str, str]] = {"description": "own worker", "prompt": "do it", "model": "sonnet"}

    def test_a_default_worker_gets_the_override_and_the_rest_keep_theirs(self) -> None:
        base = _table(_profile())
        table = _table(_profile(agent_models={"lookup": "haiku"}))
        assert table["lookup"].model == "haiku"
        assert base["lookup"].model != "haiku"
        for name in base:
            if name != "lookup":
                assert table[name].model == base[name].model

    def test_the_default_table_itself_is_not_changed(self) -> None:
        _table(_profile(agent_models={"lookup": "haiku"}))
        assert default_agents()["lookup"].model != "haiku"

    def test_a_profile_own_worker_gets_the_override(self) -> None:
        table = _table(_profile(agents={"mine": self.OWN}, agent_models={"mine": "haiku"}))
        assert table["mine"].model == "haiku"

    def test_the_advisor_is_overridden_when_named(self) -> None:
        table = _table(_profile(agent_models={"advisor": "haiku"}))
        assert table["advisor"].model == "haiku"

    def test_without_the_key_nothing_changes(self) -> None:
        assert _table(_profile()) == _table(_profile(agent_models={}))
        assert _profile().agent_models == {}

    def test_an_unknown_name_is_reported_by_validate(self) -> None:
        problems = _profile(agent_models={"nope": "haiku"}).validate()
        assert any("agent_models" in p and "nope" in p for p in problems)
        assert not any("agent_models" in p for p in _profile(agent_models={"lookup": "haiku"}).validate())

    @pytest.mark.parametrize("bad", [["lookup"], "haiku"])
    def test_a_non_object_block_is_rejected(self, bad: Any) -> None:
        with pytest.raises(ConfigError):
            _profile(agent_models=bad)

    @pytest.mark.parametrize("value", [1, "", "  ", None, ["haiku"]])
    def test_a_bad_model_value_is_rejected(self, value: Any) -> None:
        with pytest.raises(ConfigError):
            _profile(agent_models={"lookup": value})

    def test_a_bad_name_is_rejected(self) -> None:
        with pytest.raises(ConfigError):
            _profile(agent_models={"Look Up": "haiku"})


class TestDeniedPathNotes:
    """Repeated denials seen in the transcripts are met by naming the right path in the prompts."""

    ASSETS = Path(__file__).resolve().parents[2] / "src" / "slack_cli_agent" / "assets"

    @pytest.mark.parametrize("name", ["handoff", "probe", "analyst", "coder"])
    def test_workers_are_told_the_config_dir_is_unreadable_and_what_to_use(self, name: str) -> None:
        text = (self.ASSETS / "agents" / f"{name}.md").read_text(encoding="utf-8")
        assert "~/.config" in text and "gws auth status" in text and "profile get" in text

    def test_the_delegation_note_sends_date_to_handoff_and_names_the_denied_tools(self) -> None:
        text = (self.ASSETS / "prompts" / "flow_delegation_note.md").read_text(encoding="utf-8")
        assert "ToolSearch" in text and "`date`" in text


class TestToolAllowlist:
    """Tools a worker's prompt gives no job for are not granted."""

    @staticmethod
    def _tools(name: str) -> set[str]:
        return set(default_agents()[name].tools or ())

    def test_executor_and_handoff_cannot_edit_files(self) -> None:
        for name in ("executor", "handoff"):
            assert "Edit" not in self._tools(name)
        assert "Write" in self._tools("executor")
        assert {"WebSearch", "WebFetch"} <= self._tools("handoff")

    def test_workers_that_edit_files_for_a_living_keep_edit_and_write(self) -> None:
        for name in ("coder", "vault", "writer"):
            assert {"Edit", "Write"} <= self._tools(name)

    def test_read_only_workers_have_no_write_tools(self) -> None:
        for name in ("lookup", "analyst", "probe", "verifier", "slack", "advisor"):
            assert not {"Edit", "Write"} & self._tools(name)
