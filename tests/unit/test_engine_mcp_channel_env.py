"""The turn's channel reaches MCP server env via the McpServerSpec.turn_env `channel` key and
EngineRequest.turn_context.

The env variable name and server are org config; the wiring is shared. The
channel token stays opaque to the engine layer, like request_id. All three
engines must treat the same profile alike.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from slack_cli_agent.config.profile import McpServerSpec, Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.base import Engine, EngineRequest
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.tool_selection import ToolAccess, ToolSelection

_ENGINES: dict[str, Callable[[Profile, RuntimeSettings], Engine]] = {
    "claude": ClaudeEngine,
    "codex": CodexEngine,
    "gemini": GeminiEngine,
}

_channel_var = "POST_CHANNEL"
_channel = "C01EWFYL077"


class TestChannelEnvSpec:
    def _spec(self) -> McpServerSpec:
        return McpServerSpec.from_dict(
            "mermaid", {"command": "머메이드", "turn_env": {_channel_var: "channel"}}
        )

    def test_channel_token_present_puts_in_its_value(self) -> None:
        assert self._spec().turn_env_for(
            can_act=False, turn_context={"channel": _channel}
        ) == {_channel_var: _channel}

    def test_channel_is_injected_in_read_turn_too(self) -> None:
        # # The channel guard does not depend on write ability: even a read turn must know which channel.
        assert self._spec().turn_env_for(
            can_act=True, turn_context={"channel": _channel}
        ) == {_channel_var: _channel}

    def test_blank_channel_token_drops_the_variable(self) -> None:
        # # An empty value is omitted entirely so the server reads it as unset and uses its default.
        assert self._spec().turn_env_for(can_act=True, turn_context={"channel": ""}) == {}

    def test_without_a_context_the_variable_is_dropped(self) -> None:
        assert self._spec().turn_env_for(can_act=True) == {}

    def test_an_unknown_context_key_is_blocked_at_load(self) -> None:
        with pytest.raises(ConfigError):
            McpServerSpec.from_dict(
                "mermaid", {"command": "머메이드", "turn_env": {_channel_var: "없는키"}}
            )

    def test_can_act_and_channel_used_together_on_one_server(self) -> None:
        spec = McpServerSpec.from_dict(
            "둘다",
            {"command": "서버", "turn_env": {"WRITE": "can_act", _channel_var: "channel"}},
        )
        assert spec.turn_env_for(can_act=True, turn_context={"channel": _channel}) == {
            "WRITE": "1",
            _channel_var: _channel,
        }
        # # Read turn: the write gate drops out and only the channel remains.
        assert spec.turn_env_for(can_act=False, turn_context={"channel": _channel}) == {
            _channel_var: _channel,
        }


def _profile(engine_type: str) -> Profile:
    return Profile.from_dict({
        "name": "봇",
        "primary_engine": {"type": engine_type, "binary": f"/usr/bin/{engine_type}", "model": "m"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "mcp_servers": {"mermaid": {"command": "머메이드", "turn_env": {_channel_var: "channel"}}},
    })


def _command(engine_type: str, turn_context: dict[str, str], workdir: Path) -> str:
    engine = _ENGINES[engine_type](_profile(engine_type), RuntimeSettings())
    request = EngineRequest(
        prompt="프롬프트", system_prompt="지침",
        session_id="11111111-1111-1111-1111-111111111111", resume=False,
        model="m", effort="medium", workdir=workdir,
        # # The server name must be on the allow list for claude to attach it. Bundled
        # # with lookups so the read-turn character stays the same.
        tools=ToolSelection(
            access=ToolAccess.ALLOWLIST, names=("Read", "Grep", "mcp__mermaid__render"),
            lookups=frozenset({"mcp__mermaid__render"}),
        ),
        turn_context=turn_context,
    )
    engine.prepare(request)
    body = " ".join(engine.build_command(request))
    # agy writes its servers to a file in prepare() rather than the command.
    config = workdir / ".agents" / "mcp_config.json"
    if config.is_file():
        body += " " + config.read_text(encoding="utf-8")
    return body


@pytest.mark.parametrize("engine_type", sorted(_ENGINES))
class TestChannelEnvWiring:
    def test_channel_present_puts_channel_token_in_the_command(
        self, engine_type: str, tmp_path: Path
    ) -> None:
        body = _command(engine_type, {"channel": _channel}, tmp_path)
        assert _channel_var in body
        assert _channel in body

    def test_when_the_context_is_empty_the_channel_variable_is_missing(
        self, engine_type: str, tmp_path: Path
    ) -> None:
        body = _command(engine_type, {}, tmp_path)
        assert _channel_var not in body
