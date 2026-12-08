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

_채널변수 = "POST_CHANNEL"
_채널 = "C01EWFYL077"


class TestChannelEnvSpec:
    def _spec(self) -> McpServerSpec:
        return McpServerSpec.from_dict(
            "mermaid", {"command": "머메이드", "turn_env": {_채널변수: "channel"}}
        )

    def test_채널_토큰이_있으면_그_값을_넣는다(self) -> None:
        assert self._spec().turn_env_for(
            can_act=False, turn_context={"channel": _채널}
        ) == {_채널변수: _채널}

    def test_읽기_턴에도_채널은_주입된다(self) -> None:
        # # The channel guard does not depend on write ability: even a read turn must know which channel.
        assert self._spec().turn_env_for(
            can_act=True, turn_context={"channel": _채널}
        ) == {_채널변수: _채널}

    def test_채널_토큰이_비면_변수를_뺀다(self) -> None:
        # # An empty value is omitted entirely so the server reads it as unset and uses its default.
        assert self._spec().turn_env_for(can_act=True, turn_context={"channel": ""}) == {}

    def test_맥락이_없으면_변수를_뺀다(self) -> None:
        assert self._spec().turn_env_for(can_act=True) == {}

    def test_모르는_맥락키는_로드에서_막는다(self) -> None:
        with pytest.raises(ConfigError):
            McpServerSpec.from_dict(
                "mermaid", {"command": "머메이드", "turn_env": {_채널변수: "없는키"}}
            )

    def test_can_act_와_channel_을_한_서버에서_함께_쓴다(self) -> None:
        spec = McpServerSpec.from_dict(
            "둘다",
            {"command": "서버", "turn_env": {"WRITE": "can_act", _채널변수: "channel"}},
        )
        assert spec.turn_env_for(can_act=True, turn_context={"channel": _채널}) == {
            "WRITE": "1",
            _채널변수: _채널,
        }
        # # Read turn: the write gate drops out and only the channel remains.
        assert spec.turn_env_for(can_act=False, turn_context={"channel": _채널}) == {
            _채널변수: _채널,
        }


def _profile(engine_type: str) -> Profile:
    return Profile.from_dict({
        "name": "봇",
        "primary_engine": {"type": engine_type, "binary": f"/usr/bin/{engine_type}", "model": "m"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "mcp_servers": {"mermaid": {"command": "머메이드", "turn_env": {_채널변수: "channel"}}},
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
    본문 = " ".join(engine.build_command(request))
    # agy writes its servers to a file in prepare() rather than the command.
    config = workdir / ".agents" / "mcp_config.json"
    if config.is_file():
        본문 += " " + config.read_text(encoding="utf-8")
    return 본문


@pytest.mark.parametrize("engine_type", sorted(_ENGINES))
class TestChannelEnvWiring:
    def test_채널이_있으면_명령에_채널토큰이_실린다(
        self, engine_type: str, tmp_path: Path
    ) -> None:
        본문 = _command(engine_type, {"channel": _채널}, tmp_path)
        assert _채널변수 in 본문
        assert _채널 in 본문

    def test_맥락이_비면_채널변수가_빠진다(
        self, engine_type: str, tmp_path: Path
    ) -> None:
        본문 = _command(engine_type, {}, tmp_path)
        assert _채널변수 not in 본문
