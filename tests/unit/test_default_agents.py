"""Core default subagents and the per-engine advisor setting."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from slack_cli_agent.config.default_agents import default_agents
from slack_cli_agent.config.profile import DEFAULT_ADVISOR_MODEL, Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import Engine
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.registry import default_registry
from slack_cli_agent.engine.runner import FallbackEngine
from slack_cli_agent.prompt.library import PromptLibrary

NAMES = {
    "lookup", "analyst", "executor", "coder", "vault", "probe", "verifier", "writer", "slack", "advisor",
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
