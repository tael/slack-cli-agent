"""What differs between engines is declared on the Engine class, not decided
by comparing the profile's engine type to a name."""

from __future__ import annotations

import re
from pathlib import Path

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.agent_definition import ADVISOR_NAME
from slack_cli_agent.config.profile import DEFAULT_ADVISOR_MODEL, Profile
from slack_cli_agent.engine.base import Engine
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.prompt.sections import CompositionContext
from slack_cli_agent.prompt.self_config_sections import SelfConfigDetailSection

SRC = Path(__file__).resolve().parents[2] / "src" / "slack_cli_agent"
_NAME_BRANCH = re.compile(r"""\.type\s*[!=]=\s*["'](claude|codex|gemini)["']""")


def test_src_has_no_branch_comparing_engine_names() -> None:
    found = [
        f"{path.relative_to(SRC)}:{number}"
        for path in SRC.rglob("*.py")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if _NAME_BRANCH.search(line)
    ]
    assert found == []


def test_per_engine_declared_value() -> None:
    assert ClaudeEngine.takes_subagents and not CodexEngine.takes_subagents
    assert not GeminiEngine.takes_subagents
    assert ClaudeEngine.reads_settings_documents
    assert not CodexEngine.reads_settings_documents and not GeminiEngine.reads_settings_documents
    assert CodexEngine.writes_generated_images and CodexEngine.default_home == ".codex"
    assert not ClaudeEngine.writes_generated_images
    assert CodexEngine.home_config_probe == ("config.toml", ("mcp", "list"))
    assert ClaudeEngine.home_config_probe is None
    assert "claude -p --model" in ClaudeEngine.model_id_note
    assert CodexEngine.model_id_note == "" and Engine.model_id_note == ""


def _profile(engine_type: str) -> Profile:
    return Profile.from_dict({
        "name": "t",
        "primary_engine": {"type": engine_type, "binary": engine_type, "model": "m"},
        "state_dir": "/tmp/engine-declarations-test",
    })


def test_default_worker_follows_engine_declaration() -> None:
    spec = _profile("someengine").primary_engine
    table = _profile("someengine").agents_for(spec, engine_takes_subagents=True)
    assert table[ADVISOR_NAME].model == DEFAULT_ADVISOR_MODEL
    assert _profile("claude").agents_for(
        _profile("claude").primary_engine, engine_takes_subagents=False,
    ) == {}


def test_the_model_id_guidance_is_the_handed_over_phrase() -> None:
    owner = CompositionContext(principal=Principal(
        user_id="U", channel="C", trust=TrustLevel.OWNER, is_direct_message=False,
    ))
    text = SelfConfigDetailSection(_profile("codex"), model_id_note="모델 ID 확인 안내").render(owner)
    assert "- 모델 ID 확인 안내" in text
    assert "claude -p" not in SelfConfigDetailSection(_profile("claude")).render(owner)
