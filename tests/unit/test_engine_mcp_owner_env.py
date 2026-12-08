"""Owner turns are injected into the MCP server env through a shared gate.

The render MCP server only allows posting to other channels when the env
variable is "1", so it is set on owner turns and omitted otherwise (the server
reads unset as the guarded default).

`is_owner` is a boolean gate like `can_act`, derived by the engine from
EngineRequest.trust_level. All three engines must treat the same profile the same way.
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
from slack_cli_agent.engine.tool_selection import ToolAccess, ToolSelection

_ENGINES: dict[str, Callable[[Profile, RuntimeSettings], Engine]] = {
    "claude": ClaudeEngine,
    "codex": CodexEngine,
    "gemini": GeminiEngine,
}

_소유자변수 = "POST_ANY"


class TestOwnerEnvSpec:
    def _spec(self) -> McpServerSpec:
        return McpServerSpec.from_dict(
            "mermaid", {"command": "머메이드", "turn_env": {_소유자변수: "is_owner"}}
        )

    def test_소유자_턴이면_변수를_1로_넣는다(self) -> None:
        assert self._spec().turn_env_for(can_act=False, is_owner=True) == {
            _소유자변수: "1"
        }

    def test_비소유자_턴이면_변수를_뺀다(self) -> None:
        # Omit the variable instead of setting it empty, so the server reads unset (guard active) as the default.
        assert self._spec().turn_env_for(can_act=True, is_owner=False) == {}

    def test_기본값은_비소유자다(self) -> None:
        assert self._spec().turn_env_for(can_act=True) == {}

    def test_소유자_게이트는_쓰기여부와_독립이다(self) -> None:
        assert self._spec().turn_env_for(can_act=False, is_owner=True) == {
            _소유자변수: "1"
        }

    def test_모르는_맥락키는_로드에서_막는다(self) -> None:
        with pytest.raises(ConfigError):
            McpServerSpec.from_dict(
                "mermaid", {"command": "머메이드", "turn_env": {_소유자변수: "없는키"}}
            )

    def test_세_게이트와_채널을_한_서버에서_함께_쓴다(self) -> None:
        spec = McpServerSpec.from_dict(
            "모두",
            {
                "command": "서버",
                "turn_env": {
                    "WRITE": "can_act",
                    "ANY": "is_owner",
                    "CH": "channel",
                },
            },
        )
        assert spec.turn_env_for(
            can_act=True, is_owner=True, turn_context={"channel": "C1"}
        ) == {"WRITE": "1", "ANY": "1", "CH": "C1"}
        assert spec.turn_env_for(
            can_act=False, is_owner=False, turn_context={"channel": "C1"}
        ) == {"CH": "C1"}


def _profile(engine_type: str) -> Profile:
    return Profile.from_dict({
        "name": "봇",
        "primary_engine": {"type": engine_type, "binary": f"/usr/bin/{engine_type}", "model": "m"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "mcp_servers": {"mermaid": {"command": "머메이드", "turn_env": {_소유자변수: "is_owner"}}},
    })


def _command(engine_type: str, trust: TrustLevel, workdir: Path) -> str:
    engine = _ENGINES[engine_type](_profile(engine_type), RuntimeSettings())
    request = EngineRequest(
        prompt="프롬프트", system_prompt="지침",
        session_id="11111111-1111-1111-1111-111111111111", resume=False,
        model="m", effort="medium", workdir=workdir,
        # claude attaches a server only if its name is in the allowlist. Declaring it as a
        # lookup keeps the read-turn character.
        tools=ToolSelection(
            access=ToolAccess.ALLOWLIST, names=("Read", "Grep", "mcp__mermaid__render"),
            lookups=frozenset({"mcp__mermaid__render"}),
        ),
        trust_level=trust,
    )
    engine.prepare(request)
    본문 = " ".join(engine.build_command(request))
    # agy writes its servers to a file in prepare() rather than the command.
    config = workdir / ".agents" / "mcp_config.json"
    if config.is_file():
        본문 += " " + config.read_text(encoding="utf-8")
    return 본문


@pytest.mark.parametrize("engine_type", sorted(_ENGINES))
class TestOwnerEnvWiring:
    def test_소유자_턴이면_명령에_소유자변수가_실린다(
        self, engine_type: str, tmp_path: Path
    ) -> None:
        본문 = _command(engine_type, TrustLevel.OWNER, tmp_path)
        assert _소유자변수 in 본문

    def test_비소유자_턴이면_명령에_소유자변수가_없다(
        self, engine_type: str, tmp_path: Path
    ) -> None:
        본문 = _command(engine_type, TrustLevel.GENERAL, tmp_path)
        assert _소유자변수 not in 본문
