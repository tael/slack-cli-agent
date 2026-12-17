"""MCP credentials injected from outside the profile: all three engines must resolve the placeholders."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.base import Engine, EngineRequest
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine

#: type[Engine] would block the call because Engine is abstract; annotate the constructor signature.
_ENGINES: dict[str, Callable[[Profile, RuntimeSettings], Engine]] = {
    "claude": ClaudeEngine,
    "codex": CodexEngine,
    "gemini": GeminiEngine,
}


def _profile(engine_type: str, env_value: str) -> Profile:
    return Profile.from_dict({
        "name": "봇",
        "primary_engine": {"type": engine_type, "binary": f"/usr/bin/{engine_type}", "model": "m"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "mcp_servers": {"깃허브": {"command": "서버", "env": {"GITHUB_TOKEN": env_value}}},
    })


def _request(workdir: Path) -> EngineRequest:
    return EngineRequest(
        prompt="프롬프트", system_prompt="지침",
        session_id="11111111-1111-1111-1111-111111111111", resume=False,
        model="m", effort="medium", workdir=workdir,
    )


def _injected_settings(engine_type: str, profile: Profile, workdir: Path) -> str:
    engine = _ENGINES[engine_type](profile, RuntimeSettings())
    request = _request(workdir)
    engine.prepare(request)
    cmd = " ".join(engine.build_command(request))
    cmd += " " + " ".join(engine.process_env(request).values())
    config = workdir / ".agents" / "mcp_config.json"
    if config.is_file():
        cmd += " " + config.read_text(encoding="utf-8")
    return cmd


@pytest.mark.parametrize("engine_type", sorted(_ENGINES))
class TestMcpCredentialInjection:
    def test_environment_variable_notation_is_replaced_by_the_actual_value(
        self, engine_type: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GH", "진짜값")
        body = _injected_settings(engine_type, _profile(engine_type, "${env:GH}"), tmp_path)
        assert "진짜값" in body
        assert "${env:GH}" not in body

    def test_file_notation_is_replaced_by_content(
        self, engine_type: str, tmp_path: Path
    ) -> None:
        secret = tmp_path / "토큰"
        secret.write_text("파일값\n", encoding="utf-8")
        body = _injected_settings(engine_type, _profile(engine_type, f"${{file:{secret}}}"), tmp_path)
        assert "파일값" in body

    def test_when_not_found_it_fails_instead_of_passing_an_empty_value(
        self, engine_type: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty token shows up only as an MCP server auth failure, hiding the real cause."""
        monkeypatch.delenv("GH", raising=False)
        with pytest.raises(ConfigError):
            _injected_settings(engine_type, _profile(engine_type, "${env:GH}"), tmp_path)

    def test_ordinary_value_passes_through_unchanged(self, engine_type: str, tmp_path: Path) -> None:
        body = _injected_settings(engine_type, _profile(engine_type, "평문값"), tmp_path)
        assert "평문값" in body


def test_no_notation_remains_in_the_gemini_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gemini is the only engine that writes the value to disk, so a leftover placeholder shows there."""
    monkeypatch.setenv("GH", "진짜값")
    profile = _profile("gemini", "${env:GH}")
    engine = GeminiEngine(profile, RuntimeSettings())
    engine.prepare(_request(tmp_path))
    written = json.loads((tmp_path / ".agents" / "mcp_config.json").read_text(encoding="utf-8"))
    assert written["mcpServers"]["깃허브"]["env"] == {"GITHUB_TOKEN": "진짜값"}


def _remote_profile(engine_type: str, header_value: str) -> Profile:
    return Profile.from_dict({
        "name": "봇",
        "primary_engine": {"type": engine_type, "binary": f"/usr/bin/{engine_type}", "model": "m"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "mcp_servers": {
            "원격": {"url": "https://mcp.example.com/api", "headers": {"Authorization": header_value}}
        },
    })


@pytest.mark.parametrize("engine_type", sorted(_ENGINES))
class TestMcpRemoteHeaders:
    """Remote MCP auth headers must reach all three engines.

    Codex expects them as config.toml `mcp_servers.<name>.http_headers`, not as a `headers` map.
    """

    def test_header_goes_into_the_execution_config(self, engine_type: str, tmp_path: Path) -> None:
        body = _injected_settings(engine_type, _remote_profile(engine_type, "Bearer 평문값"), tmp_path)
        assert "Authorization" in body
        assert "Bearer 평문값" in body

    def test_header_notation_is_also_replaced_by_the_actual_value(
        self, engine_type: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GH", "진짜토큰")
        body = _injected_settings(engine_type, _remote_profile(engine_type, "${env:GH}"), tmp_path)
        assert "진짜토큰" in body
        assert "${env:GH}" not in body


def _argv_and_env(profile: Profile, workdir: Path) -> tuple[list[str], dict[str, str]]:
    engine = CodexEngine(profile, RuntimeSettings())
    request = _request(workdir)
    return engine.build_command(request), engine.process_env(request)


class TestCodexKeepsMcpSecretsOffTheCommandLine:
    def test_remote_header_value_is_in_env_not_argv(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GH", "Bearer gho_secretvalue")
        argv, env = _argv_and_env(_remote_profile("codex", "${env:GH}"), tmp_path)
        assert not any("gho_secretvalue" in arg for arg in argv)
        var = next(arg.split("=", 1)[1].strip('"') for arg in argv if "env_http_headers.Authorization=" in arg)
        assert env[var] == "Bearer gho_secretvalue"

    def test_literal_header_value_is_also_kept_off_argv(self, tmp_path: Path) -> None:
        argv, env = _argv_and_env(_remote_profile("codex", "Bearer literalsecret"), tmp_path)
        assert not any("literalsecret" in arg for arg in argv)
        assert "Bearer literalsecret" in env.values()

    def test_stdio_env_resolved_from_a_reference_is_forwarded_by_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GH", "gho_stdiosecret")
        argv, env = _argv_and_env(_profile("codex", "${env:GH}"), tmp_path)
        assert not any("gho_stdiosecret" in arg for arg in argv)
        assert env["GITHUB_TOKEN"] == "gho_stdiosecret"
        assert any(arg.endswith('.env_vars=["GITHUB_TOKEN"]') for arg in argv)

    def test_same_env_name_with_different_values_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("A", "one")
        monkeypatch.setenv("B", "two")
        profile = Profile.from_dict({
            "name": "봇",
            "primary_engine": {"type": "codex", "binary": "/usr/bin/codex", "model": "m"},
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "mcp_servers": {
                "a": {"command": "x", "env": {"TOKEN": "${env:A}"}},
                "b": {"command": "y", "env": {"TOKEN": "${env:B}"}},
            },
        })
        with pytest.raises(ConfigError):
            _argv_and_env(profile, tmp_path)


def _claude_argv_and_env(profile: Profile, workdir: Path) -> tuple[list[str], dict[str, str]]:
    engine = ClaudeEngine(profile, RuntimeSettings())
    request = _request(workdir)
    return engine.build_command(request), engine.process_env(request)


def _mcp_config(argv: list[str]) -> dict:
    return json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]


class TestClaudeKeepsMcpSecretsOffTheCommandLine:
    def test_remote_header_is_a_reference_and_the_value_is_in_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GH", "Bearer gho_secretvalue")
        argv, env = _claude_argv_and_env(_remote_profile("claude", "${env:GH}"), tmp_path)
        assert not any("gho_secretvalue" in arg for arg in argv)
        ref = _mcp_config(argv)["원격"]["headers"]["Authorization"]
        assert ref.startswith("${SCA_MCP_") and ref.endswith("}")
        assert env[ref[2:-1]] == "Bearer gho_secretvalue"

    def test_literal_header_value_is_also_kept_off_argv(self, tmp_path: Path) -> None:
        argv, env = _claude_argv_and_env(_remote_profile("claude", "Bearer literalsecret"), tmp_path)
        assert not any("literalsecret" in arg for arg in argv)
        assert "Bearer literalsecret" in env.values()

    def test_stdio_env_is_a_reference_and_the_value_is_in_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GH", "gho_stdiosecret")
        argv, env = _claude_argv_and_env(_profile("claude", "${env:GH}"), tmp_path)
        assert not any("gho_stdiosecret" in arg for arg in argv)
        ref = _mcp_config(argv)["깃허브"]["env"]["GITHUB_TOKEN"]
        assert env[ref[2:-1]] == "gho_stdiosecret"

    def test_servers_with_the_same_env_name_keep_separate_values(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("A", "one")
        monkeypatch.setenv("B", "two")
        profile = Profile.from_dict({
            "name": "봇",
            "primary_engine": {"type": "claude", "binary": "/usr/bin/claude", "model": "m"},
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "mcp_servers": {
                "a": {"command": "x", "env": {"TOKEN": "${env:A}"}},
                "b": {"command": "y", "env": {"TOKEN": "${env:B}"}},
            },
        })
        _, env = _claude_argv_and_env(profile, tmp_path)
        assert sorted(env.values()) == ["one", "two"]
