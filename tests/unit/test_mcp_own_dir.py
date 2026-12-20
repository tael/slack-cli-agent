"""Flags MCP servers and skill links that point into another bot's state directory."""

from __future__ import annotations

from pathlib import Path

from slack_cli_agent.config.profile import McpServerSpec
from slack_cli_agent.engine.mcp_health import foreign_bot_mcp_paths


def _spec(name: str, command: str, *args: str) -> McpServerSpec:
    return McpServerSpec.from_dict(name, {"command": command, "args": list(args)})


def test_catches_a_server_in_another_bots_directory(tmp_path: Path) -> None:
    (tmp_path / ".examplebot" / "persona").mkdir(parents=True)
    (tmp_path / ".guchi" / "persona").mkdir(parents=True)
    servers = {
        "slack": _spec("slack", "/usr/bin/python3", str(tmp_path / ".examplebot/mcp/slack_readonly.py")),
        "own": _spec("own", "/usr/bin/python3", str(tmp_path / ".guchi/mcp/x.py")),
        "shared": _spec("shared", str(tmp_path / ".venv-global/bin/python"), "-V"),
    }
    found = foreign_bot_mcp_paths(servers, tmp_path / ".guchi", home=str(tmp_path))
    assert len(found) == 1 and found[0].startswith("slack :")


def test_common_directory_without_persona_passes_through(tmp_path: Path) -> None:
    (tmp_path / ".mcp").mkdir()
    servers = {"sf": _spec("sf", "/usr/bin/uvx", "--service-config-file", str(tmp_path / ".mcp/c.yaml"))}
    assert foreign_bot_mcp_paths(servers, tmp_path / ".guchi", home=str(tmp_path)) == []


def test_catches_a_skill_link_pointing_to_another_bots_directory(tmp_path: Path) -> None:
    from slack_cli_agent.engine.mcp_health import foreign_bot_skill_links

    (tmp_path / ".examplebot" / "persona").mkdir(parents=True)
    (tmp_path / ".examplebot" / "skills" / "a").mkdir(parents=True)
    inst = tmp_path / ".guchi" / "skills" / "installed"
    inst.mkdir(parents=True)
    (inst / "a").symlink_to(tmp_path / ".examplebot" / "skills" / "a")
    (inst / "b").mkdir()
    (tmp_path / ".claude" / "skills" / "c").mkdir(parents=True)
    (inst / "c").symlink_to(tmp_path / ".claude" / "skills" / "c")
    found = foreign_bot_skill_links(tmp_path / ".guchi", home=str(tmp_path))
    assert found == [f"skill a : 다른 봇 디렉터리 {tmp_path.resolve() / '.examplebot'} 로 가는 링크"]
