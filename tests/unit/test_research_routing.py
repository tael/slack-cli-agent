"""Gemini-first clause on the lookup worker: only with a usable gemini engine."""

from __future__ import annotations

import shutil
from typing import Any

import pytest

from slack_cli_agent.config import research_routing
from slack_cli_agent.config.default_agents import default_agents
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


@pytest.fixture
def which_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: name)


def test_no_gemini_engine_keeps_original(which_ok: None) -> None:
    assert _lookup_prompt(_profile()) == default_agents()["lookup"].prompt


def test_gemini_fallback_adds_clause(which_ok: None) -> None:
    prompt = _lookup_prompt(_profile(fallback="gemini"))
    original = default_agents()["lookup"].prompt
    assert prompt.startswith(original)
    assert f"{BINARY} --output-format json --model spec-model --effort low --print-timeout 300s -p" in prompt


def test_which_failure_keeps_original(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert _lookup_prompt(_profile(fallback="gemini")) == default_agents()["lookup"].prompt


def test_env_switch_off_keeps_original(which_ok: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(research_routing.DISABLE_ENV, "0")
    assert _lookup_prompt(_profile(fallback="gemini")) == default_agents()["lookup"].prompt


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
    assert _lookup_prompt(profile) == default_agents()["lookup"].prompt
