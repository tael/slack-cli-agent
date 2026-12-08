"""Turning an MCP server's env on or off by turn context, the same way in every engine.

A write-capable MCP server gets its write gate only on turns that may act, so a write tool
called on a read-only turn is refused by the server. The gate name and server name are org
config; "only on action turns" is the shared rule.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.config.profile import McpServerSpec, Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.base import Engine, EngineRequest
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.tool_selection import ToolSelection

_ENGINES: dict[str, Callable[[Profile, RuntimeSettings], Engine]] = {
    "claude": ClaudeEngine,
    "codex": CodexEngine,
    "gemini": GeminiEngine,
}

_gate = "WRITE_ENABLED"


class TestCanAct:
    def test_prohibited_turn_cannot_act(self) -> None:
        assert ToolSelection.forbid_all().can_act is False

    def test_an_unlimited_turn_acts(self) -> None:
        assert ToolSelection.unrestricted().can_act is True

    def test_not_an_action_if_only_read_only_tools(self) -> None:
        assert ToolSelection.allow(["Read", "Grep", "Glob"]).can_act is False

    def test_any_write_tool_makes_it_an_action_turn(self) -> None:
        assert ToolSelection.allow(["Read", "Bash"]).can_act is True

    def test_mcp_write_tool_also_counts_as_an_action_turn(self) -> None:
        assert ToolSelection.allow(["Read", "mcp__jira__jira_add_comment"]).can_act is True


class TestTurnEnvSpec:
    def _spec(self) -> McpServerSpec:
        return McpServerSpec.from_dict(
            "jira", {"command": "지라", "turn_env": {_gate: "can_act"}}
        )

    def test_turns_the_gate_on_for_an_action_turn(self) -> None:
        assert self._spec().turn_env_for(can_act=True) == {_gate: "1"}

    def test_gate_is_removed_when_read_turn(self) -> None:
        # Dropped, not emptied: the server reads "unset" as closed.
        assert self._spec().turn_env_for(can_act=False) == {}

    def test_an_unknown_context_key_is_blocked_at_load(self) -> None:
        with pytest.raises(ConfigError):
            McpServerSpec.from_dict("jira", {"command": "지라", "turn_env": {_gate: "언젠가"}})

    def test_without_turn_env_it_is_an_empty_map(self) -> None:
        spec = McpServerSpec.from_dict("jira", {"command": "지라"})
        assert spec.turn_env_for(can_act=True) == {}


def _profile(engine_type: str) -> Profile:
    return Profile.from_dict({
        "name": "봇",
        "primary_engine": {"type": engine_type, "binary": f"/usr/bin/{engine_type}", "model": "m"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "mcp_servers": {"jira": {"command": "지라", "turn_env": {_gate: "can_act"}}},
    })


def _command(engine_type: str, tools: ToolSelection, workdir: Path) -> str:
    engine = _ENGINES[engine_type](_profile(engine_type), RuntimeSettings())
    # Owner turn: codex forces non-owner turns read-only, which drops the gate on its own.
    request = EngineRequest(
        prompt="프롬프트", system_prompt="지침",
        session_id="11111111-1111-1111-1111-111111111111", resume=False,
        model="m", effort="medium", workdir=workdir, tools=tools,
        trust_level=TrustLevel.OWNER,
    )
    engine.prepare(request)
    body = " ".join(engine.build_command(request))
    # agy writes its servers to a file in prepare() rather than the command.
    config = workdir / ".agents" / "mcp_config.json"
    if config.is_file():
        body += " " + config.read_text(encoding="utf-8")
    return body


@pytest.mark.parametrize("engine_type", sorted(_ENGINES))
class TestTurnEnvWiring:
    def test_the_gate_is_carried_in_the_command_for_an_action_turn(
        self, engine_type: str, tmp_path: Path
    ) -> None:
        # claude only attaches a server whose name is in the allow list.
        body = _command(
            engine_type, ToolSelection.allow(["Read", "Bash", "mcp__jira__search"]), tmp_path
        )
        assert _gate in body

    def test_gate_dropped_if_read_only_turn(
        self, engine_type: str, tmp_path: Path
    ) -> None:
        body = _command(engine_type, ToolSelection.allow(["Read", "Grep"]), tmp_path)
        assert _gate not in body

    def test_prohibited_turn_drops_the_gate(
        self, engine_type: str, tmp_path: Path
    ) -> None:
        body = _command(engine_type, ToolSelection.forbid_all(), tmp_path)
        assert _gate not in body
