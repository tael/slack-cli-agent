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
    def test_무설정_claude_프로필은_기본_작업자_10종과_어드바이저를_켠다(self) -> None:
        profile = _profile()
        table = _table(profile)
        assert set(table) == NAMES
        assert table["advisor"].model == DEFAULT_ADVISOR_MODEL
        assert table["advisor"].tools == ("Read", "Grep", "Glob", "Bash")
        assert table["verifier"].model == "opus"
        assert table["lookup"].tools == ("Read", "Grep", "Glob", "WebSearch", "WebFetch")
        assert all(d.prompt for d in table.values())
        assert _advisor(profile) == DEFAULT_ADVISOR_MODEL

    def test_기본_정의는_패키지_자산에서_읽는다(self) -> None:
        assert set(default_agents()) == NAMES
        assert (Path(__file__).resolve().parents[2] / "src/slack_cli_agent/assets/agents/advisor.md").is_file()

    def test_견본_프로필의_작업자_지시문은_패키지_자산_하나만_가리킨다(self) -> None:
        """A second copy under profiles/agents drifts from the shipped one unnoticed."""
        repo = Path(__file__).resolve().parents[2]
        assets = repo / "src/slack_cli_agent/assets/agents"
        copies = sorted((repo / "profiles/agents").glob("*.md"))
        assert copies
        for copy in copies:
            assert copy.is_symlink(), copy.name
            assert copy.resolve() == (assets / copy.name).resolve()

    def test_프로필_agents_항목이_이름_단위로_이긴다(self) -> None:
        own = {"description": "내 조회", "prompt": "내 지시", "model": "haiku"}
        table = _table(_profile(agents={"lookup": own, "extra": own}))
        assert table["lookup"].prompt == "내 지시"
        assert table["lookup"].model == "haiku"
        assert set(table) == NAMES | {"extra"}

    def test_null_이나_false_는_그_기본_작업자를_끈다(self) -> None:
        table = _table(_profile(agents={"coder": None, "vault": False}))
        assert set(table) == NAMES - {"coder", "vault"}

    def test_agents_false_는_기본_전체를_끈다(self) -> None:
        profile = _profile(agents=False)
        assert _table(profile) == {}
        own = {"description": "d", "prompt": "p"}
        assert set(_table(_profile(agents=False))) == set()
        assert set(_table(_profile(agents={"x": own}))) == NAMES | {"x"}

    def test_어드바이저를_끄면_advisor_작업자도_빠진다(self) -> None:
        profile = _profile(primary_extra={"advisor": False})
        assert "advisor" not in _table(profile)
        assert _advisor(profile) == ""

    def test_엔진_advisor_모델을_바꿀_수_있다(self) -> None:
        profile = _profile(primary_extra={"advisor": {"model": "claude-x"}})
        assert _table(profile)["advisor"].model == "claude-x"


class TestOtherEngines:
    def test_gemini_primary_는_기본_작업자와_어드바이저가_모두_꺼진다(self) -> None:
        profile = _profile("gemini")
        assert _table(profile) == {}
        assert _advisor(profile) == ""
        engine = GeminiEngine(profile, RuntimeSettings())
        assert engine.has_subagents() is False
        assert engine.advisor_model() == ""

    def test_codex_도_꺼진다(self) -> None:
        engine = CodexEngine(_profile("codex"), RuntimeSettings())
        assert engine.has_subagents() is False
        assert engine.advisor_model() == ""

    def test_엔진_블록으로_다른_엔진에서도_켤_수_있다(self) -> None:
        profile = _profile("gemini", primary_extra={"agents_default": True})
        assert set(_table(profile)) == NAMES - {"advisor"}
        profile = _profile("gemini", primary_extra={"agents_default": True, "advisor": {}})
        assert set(_table(profile)) == NAMES

    def test_폴백_엔진은_이번_턴을_도는_엔진을_따른다(self, tmp_path: Path) -> None:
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

    def test_has_subagents_는_같은_표를_본다(self) -> None:
        for kind, expected in (("claude", True), ("gemini", False)):
            engine: Engine = (ClaudeEngine if kind == "claude" else GeminiEngine)(
                _profile(kind), RuntimeSettings(),
            )
            assert engine.has_subagents() is expected


class TestAdvisorNote:
    def test_패키지_기본_위치에서_읽는다(self, tmp_path: Path) -> None:
        text = PromptLibrary(tmp_path).text("ADVISOR_NOTE")
        assert 'subagent_type="advisor"' in text
        assert "[[ASK]]" in text
