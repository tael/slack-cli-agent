"""Gemini-first clause on the lookup worker: engine route, else the agy-run wrapper."""

from __future__ import annotations

import shutil
from typing import Any

import pytest

from slack_cli_agent.config import research_routing
from slack_cli_agent.config.default_agents import default_agents
from slack_cli_agent.config.gemini_worker import BRIEF_TIMEOUT_SEC
from slack_cli_agent.config.profile import Profile

BINARY = "/opt/fake/gemini-cli"
_TYPES = frozenset({"gemini"})


def _profile(primary: str = "claude", fallback: str | None = None, **gemini_extra: Any) -> Profile:
    def engine(kind: str) -> dict[str, Any]:
        binary = BINARY if kind == "gemini" else f"/usr/bin/{kind}"
        spec: dict[str, Any] = {"type": kind, "binary": binary, "model": "spec-model"}
        if kind == "gemini" and gemini_extra:
            spec["options"] = gemini_extra
        return spec

    data: dict[str, Any] = {
        "name": "bot",
        "primary_engine": engine(primary),
        "owner_user_id": "U-OWNER",
        "troubleshoot_channel": "C-T",
    }
    if fallback:
        data["fallback_engine"] = engine(fallback)
    return Profile.from_dict(data)


def _model(profile: Profile) -> str:
    found = research_routing.gemini_research(profile, _TYPES)
    assert found is not None
    return found.model


def _lookup_prompt(profile: Profile) -> str:
    claude = profile.primary_engine
    return profile.agents_for(claude, engine_takes_subagents=True, research_engine_types=_TYPES)["lookup"].prompt


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(research_routing.DISABLE_ENV, raising=False)
    monkeypatch.delenv(research_routing.MODEL_ENV, raising=False)


@pytest.fixture(autouse=True)
def _clean_agy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCA_AGY_BINARY", raising=False)


@pytest.fixture
def which_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: name)


_CASE_WORDS = ("공개 웹 조사", "유튜브", "PDF", "서증", "교차검증")


@pytest.mark.parametrize(
    ("primary", "fallback"), [("claude", None), ("codex", None), ("claude", "codex"), ("claude", "gemini")],
)
def test_clause_applies_for_any_engine_type(which_ok: None, primary: str, fallback: str | None) -> None:
    prompt = _lookup_prompt(_profile(primary=primary, fallback=fallback))
    original = default_agents()["lookup"].prompt
    assert prompt.startswith(original) and len(prompt) > len(original)
    assert "Gemini 먼저" in prompt
    for word in _CASE_WORDS:
        assert word in prompt


def test_without_gemini_engine_clause_names_wrapper(which_ok: None) -> None:
    prompt = _lookup_prompt(_profile())
    assert "slack-cli-agent agy-run --brief '<질문>'" in prompt
    assert BINARY not in prompt and "--output-format" not in prompt


def test_gemini_engine_clause_names_binary_not_wrapper(which_ok: None) -> None:
    prompt = _lookup_prompt(_profile(fallback="gemini"))
    assert BINARY in prompt and "agy-run --brief '<질문>'" not in prompt


def test_private_data_excluded_in_both_variants(which_ok: None) -> None:
    for profile in (_profile(), _profile(fallback="gemini")):
        prompt = _lookup_prompt(profile)
        assert "비밀값, 개인정보, 내부 파일 내용은 질문에 넣지 않는다" in prompt
        assert "그런 요청은 Gemini 를 거치지 않는다" in prompt


def test_agy_missing_keeps_original(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert _lookup_prompt(_profile()) == default_agents()["lookup"].prompt


def test_agy_binary_env_is_the_one_looked_up(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def which(name: str) -> None:
        seen.append(name)

    monkeypatch.setattr(shutil, "which", which)
    monkeypatch.setenv("SCA_AGY_BINARY", "/opt/other/agy")
    _lookup_prompt(_profile())
    assert seen == ["/opt/other/agy"]


def test_gemini_fallback_adds_clause(which_ok: None) -> None:
    prompt = _lookup_prompt(_profile(fallback="gemini"))
    original = default_agents()["lookup"].prompt
    assert prompt.startswith(original)
    flags = f"--output-format json --model spec-model --effort low --print-timeout {BRIEF_TIMEOUT_SEC}s -p"
    assert f"{BINARY} {flags}" in prompt


def test_which_failure_keeps_original(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert _lookup_prompt(_profile(fallback="gemini")) == default_agents()["lookup"].prompt


def test_env_switch_off_keeps_original(which_ok: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(research_routing.DISABLE_ENV, "0")
    for profile in (_profile(fallback="gemini"), _profile()):
        assert _lookup_prompt(profile) == default_agents()["lookup"].prompt


def test_model_priority(which_ok: None, monkeypatch: pytest.MonkeyPatch) -> None:
    plain = _profile(fallback="gemini")
    assert _model(plain) == "spec-model"
    monkeypatch.setenv(research_routing.MODEL_ENV, "env-model")
    assert _model(plain) == "env-model"
    configured = _profile(fallback="gemini", research_gemini_model="opt-model", research_gemini_effort="high")
    found = research_routing.gemini_research(configured, _TYPES)
    assert found is not None
    assert (found.model, found.effort) == ("opt-model", "high")
    assert "--model opt-model --effort high" in _lookup_prompt(configured)


def test_registry_research_types() -> None:
    from slack_cli_agent.engine.registry import default_registry, research_engine_types

    assert research_engine_types(default_registry()) == _TYPES


def test_empty_model_keeps_original(which_ok: None) -> None:
    profile = _profile(fallback="gemini")
    assert profile.fallback_engine is not None
    object.__setattr__(profile.fallback_engine, "model", "")
    assert research_routing.gemini_research(profile, _TYPES) is None
    assert "agy-run" in _lookup_prompt(profile)


def test_lookup_instructions_allow_only_the_wrapper() -> None:
    prompt = default_agents()["lookup"].prompt
    assert "slack-cli-agent agy-run --brief" in prompt
    assert "agy 직접 호출 금지" in prompt
    assert "그 밖의 명령(" in prompt
    assert "agy-run" in default_agents()["lookup"].description
