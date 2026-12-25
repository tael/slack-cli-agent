"""Every public Engine member must be answered deliberately by FallbackEngine.

FallbackEngine wraps two engines and is not itself named in the profile. A
member it merely inherits is computed from this wrapper's own state (for
example the profile block looked up by `name`), which is wrong or raises.
A member added to Engine fails here until it is delegated or listed with a reason.
"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import Engine, EngineRequest, EngineResponse
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.runner import EngineRunner, FallbackEngine
from slack_cli_agent.engine.switcher import EngineSwitcher
from slack_cli_agent.engine.tool_selection import ToolSelection

SETTINGS = RuntimeSettings()

_DATA = "data attribute: a class constant of the engine, not computed from wrapper state"
_PURE = "pure function of its arguments and class constants; reads no profile block and no per-instance state"
_STATE = "uses the instruction ledger on the wrapper instance itself; no profile block involved"

#: Public Engine members FallbackEngine inherits on purpose, with the reason each is safe.
INHERITED_OK: dict[str, str] = {
    "AUTH_FAILURE_API_STATUS": _DATA,
    "AUTH_FAILURE_MARKERS": _DATA,
    "AUTH_FAILURE_NOTE": _DATA,
    "TOOL_ALLOW_NOTE": _DATA,
    "TOOL_BAN_NOTE": _DATA,
    "TOOL_READONLY_NOTE": _DATA,
    "announces_readable_paths": _DATA,
    "capabilities": _DATA,
    "ccusage_reports_consumption": _DATA,
    "dedups_resumed_instructions": _DATA,
    "default_home": _DATA,
    "delegates_research": "data attribute: a class constant read from the registry classes, never from the wrapper",
    "enforces_tool_ban": _DATA,
    "home_config_probe": _DATA,
    "instruction_refresh_after": _DATA,
    "model_id_note": _DATA,
    "reads_settings_documents": _DATA,
    "records_resumed_instructions": _DATA,
    "shell_always_attached": _DATA,
    "streams_progress": _DATA,
    "supported_efforts": _DATA,
    "takes_subagents": _DATA,
    "writes_generated_images": _DATA,
    "configured_capabilities": "static factory taking a spec; the registry calls it on the engine class",
    "adapter_notes": _PURE,
    "blocks_outbound_writes": _PURE,
    "detect_auth_failure": _PURE,
    "detect_model_outage": _PURE,
    "footprint_for": _PURE,
    "has_subagents": _PURE,
    "instructions_for": _STATE,
    "note_delivered": _STATE,
    "prepare": _PURE,
    "process_env": _PURE,
    "progress_tool_name": _PURE,
    "prompt_with_instructions": _STATE,
    "recover_silenced_answer": _PURE,
    "resolve_effort": _PURE,
    "spawn_mcp_servers": _PURE,
    "tool_allow_note": _PURE,
    "tool_ban_note": _PURE,
    "tools_already_ran": _PURE,
    "transport_for": _PURE,
    "write_paths_note": _PURE,
}

#: Members the dummy-argument sweep skips, with the reason.
SKIPPED_IN_SWEEP: dict[str, str] = {
    "configured_capabilities": "static factory needing a spec, not an instance member",
}

PUBLIC_ENGINE_MEMBERS = sorted(name for name in dir(Engine) if not name.startswith("_"))


def _own(name: str) -> bool:
    return name in vars(FallbackEngine)


@pytest.mark.parametrize("name", PUBLIC_ENGINE_MEMBERS)
def test_every_engine_member_is_delegated_or_listed(name: str) -> None:
    assert _own(name) or name in INHERITED_OK, (
        f"Engine.{name} is inherited by FallbackEngine unclassified. Delegate it to self._planned() "
        "in FallbackEngine, or add it to INHERITED_OK with the reason inheriting is correct."
    )


def test_inherited_ok_has_no_stale_entries() -> None:
    stale = [name for name in INHERITED_OK if name not in PUBLIC_ENGINE_MEMBERS or _own(name)]
    assert stale == []


def _profile(tmp_path: Path) -> Profile:
    return Profile.from_dict({
        "name": "example",
        "primary_engine": {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
        "fallback_engine": {"type": "codex", "binary": "codex", "model": "gpt-5"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "state_dir": str(tmp_path / "state"),
    })


def _fallback(tmp_path: Path) -> FallbackEngine:
    profile = _profile(tmp_path)
    primary = ClaudeEngine(profile, SETTINGS)
    secondary = CodexEngine(profile, SETTINGS)
    return FallbackEngine(primary, secondary, EngineSwitcher(tmp_path / "engine_state.json"), EngineRunner(SETTINGS))


def _request(workdir: Path) -> EngineRequest:
    return EngineRequest(
        prompt="안녕", system_prompt="시스템 지침", session_id="11111111-1111-1111-1111-111111111111",
        resume=False, model="claude-sonnet-5", effort="medium", workdir=workdir,
        readable_dirs=(Path("/tmp/a"),), tools=ToolSelection.allow(["Read"]), trust_level=TrustLevel.GENERAL,
    )


def _response() -> EngineResponse:
    return EngineResponse(ok=True, body="ok", session_id=None, model_actual=None, elapsed=0.1, turns=1, usage=None)


def _dummy(param: str, workdir: Path) -> Any:
    table: dict[str, Any] = {
        "request": _request(workdir), "response": _response(), "paths": [Path("/tmp/a")], "line": "",
        "stdout": "", "stderr": "", "returncode": 0, "env": {}, "interactive_session": False,
    }
    if param not in table:
        raise AssertionError(f"no dummy argument for parameter {param!r}; extend _dummy or skip the member")
    return table[param]


def _call_all(engine: FallbackEngine, workdir: Path) -> list[str]:
    called = []
    for name in PUBLIC_ENGINE_MEMBERS:
        if name in SKIPPED_IN_SWEEP:
            continue
        member = getattr(engine, name)
        if callable(member):
            required = [
                p.name for p in inspect.signature(member).parameters.values()
                if p.default is inspect.Parameter.empty and p.kind is p.POSITIONAL_OR_KEYWORD
            ]
            member(*[_dummy(param, workdir) for param in required])
        called.append(name)
    return called


class TestRealFallbackEngine:
    def test_every_member_can_be_read_before_the_switch_is_approved(self, tmp_path: Path) -> None:
        fallback = _fallback(tmp_path)
        assert _call_all(fallback, tmp_path)
        assert fallback.spec is fallback.primary.spec

    def test_every_member_can_be_read_after_the_switch_is_approved(self, tmp_path: Path) -> None:
        fallback = _fallback(tmp_path)
        fallback.switcher.begin_switch("limit")
        fallback.switcher.approve()
        assert _call_all(fallback, tmp_path)
        assert fallback.spec is fallback.secondary.spec
        assert fallback.spec.type == "codex"
