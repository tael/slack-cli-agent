"""All three engines must treat env on remote MCP servers alike.

env is the environment of a spawned stdio process; remote servers spawn none, so
claude's remote entry (type/url/headers) and agy's serverUrl entry have no slot for it.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import Engine, EngineRequest
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine

_ENGINES: dict[str, Callable[[Profile, RuntimeSettings], Engine]] = {
    "claude": ClaudeEngine,
    "codex": CodexEngine,
    "gemini": GeminiEngine,
}

_key = "원격환경키"
_value = "원격환경값"


def _profile(engine_type: str, server: dict[str, object]) -> Profile:
    return Profile.from_dict({
        "name": "봇",
        "primary_engine": {"type": engine_type, "binary": f"/usr/bin/{engine_type}", "model": "m"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "mcp_servers": {"서버": server},
    })


def _injected_settings(engine_type: str, profile: Profile, workdir: Path) -> str:
    engine = _ENGINES[engine_type](profile, RuntimeSettings())
    request = EngineRequest(
        prompt="프롬프트", system_prompt="지침",
        session_id="11111111-1111-1111-1111-111111111111", resume=False,
        model="m", effort="medium", workdir=workdir,
    )
    engine.prepare(request)
    body = " ".join(engine.build_command(request) + list(engine.process_env(request).values()))
    config = workdir / ".agents" / "mcp_config.json"
    if config.is_file():
        body += " " + config.read_text(encoding="utf-8")
    return body


@pytest.mark.parametrize("engine_type", sorted(_ENGINES))
class TestMcpRemoteEnv:
    def test_remote_server_env_is_loaded_into_no_engine(
        self, engine_type: str, tmp_path: Path
    ) -> None:
        body = _injected_settings(
            engine_type,
            _profile(engine_type, {"url": "https://mcp.example.com/api", "env": {_key: _value}}),
            tmp_path,
        )
        assert _key not in body
        assert _value not in body

    def test_stdio_server_env_is_carried_by_all_three_engines(
        self, engine_type: str, tmp_path: Path
    ) -> None:
        body = _injected_settings(
            engine_type, _profile(engine_type, {"command": "서버", "env": {_key: _value}}), tmp_path
        )
        assert _key in body
        assert _value in body
