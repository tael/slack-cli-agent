"""Owner turns inherit the operator's Claude Code MCP servers.

Read from ~/.claude.json at startup instead of copying into profiles, which would
drift. Non-owner turns stay isolated.
"""

from __future__ import annotations

import json
from pathlib import Path

from test_engine import profile_with, request
from test_engine_capability import SETTINGS

from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.config.operator_mcp import (
    inherit_operator_mcp,
    operator_mcp_servers,
    owner_mcp_tool_patterns,
)
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.tool_selection import ToolSelection

CLAUDE = {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"}
CODEX = {"type": "codex", "binary": "codex", "model": "gpt-5.6-sol"}
GEMINI = {"type": "gemini", "binary": "agy", "model": "gemini-3.8-flash"}


def write_operator_config(home: Path, servers: dict) -> Path:
    path = home / ".claude.json"
    path.write_text(json.dumps({"mcpServers": servers, "projects": {}}), encoding="utf-8")
    return path


def with_flag(profile, enabled: bool = True):
    from dataclasses import replace

    return replace(profile, settings_override={"inherit_operator_mcp": enabled})


def mcp_config(cmd: list[str]) -> dict:
    if "--mcp-config" not in cmd:
        return {}
    return json.loads(cmd[cmd.index("--mcp-config") + 1])["mcpServers"]


class TestOperatorSettingsReading:
    def test_reads_user_scope_server_as_owner_only(self, isolate_home: Path) -> None:
        path = write_operator_config(isolate_home, {
            "google-workspace": {"type": "stdio", "command": "uvx", "args": ["workspace-mcp"], "env": {"A": "1"}},
            "github": {"type": "http", "url": "https://example.test/mcp/", "headers": {"Authorization": "x"}},
        })
        servers = operator_mcp_servers(path)
        assert set(servers) == {"google-workspace", "github"}
        assert all(spec.owner_only for spec in servers.values())
        assert servers["google-workspace"].args == ("workspace-mcp",)
        assert servers["github"].is_remote

    def test_an_item_with_neither_command_nor_address_is_skipped(self, isolate_home: Path) -> None:
        path = write_operator_config(isolate_home, {"broken": {"type": "stdio"}, "ok": {"command": "x"}})
        assert set(operator_mcp_servers(path)) == {"ok"}

    def test_missing_file_gives_empty_result(self, isolate_home: Path) -> None:
        assert operator_mcp_servers(isolate_home / ".claude.json") == {}


class TestProfileMerge:
    def test_config_off_leaves_things_as_is(self, tmp_path: Path, isolate_home: Path) -> None:
        write_operator_config(isolate_home, {"google-workspace": {"command": "uvx"}})
        profile = with_flag(profile_with(CLAUDE, tmp_path=tmp_path), enabled=False)
        assert inherit_operator_mcp(profile) is profile

    def test_adds_operator_server_when_config_is_on(self, tmp_path: Path, isolate_home: Path) -> None:
        write_operator_config(isolate_home, {"google-workspace": {"command": "uvx"}})
        profile = inherit_operator_mcp(with_flag(profile_with(CLAUDE, tmp_path=tmp_path)))
        assert profile.mcp_servers["google-workspace"].owner_only

    def test_same_name_prefers_profile_item(self, tmp_path: Path, isolate_home: Path) -> None:
        write_operator_config(isolate_home, {"jira": {"command": "operator-jira"}})
        profile = with_flag(profile_with(CLAUDE, tmp_path=tmp_path, mcp_servers={"jira": {"command": "jira-mcp"}}))
        merged = inherit_operator_mcp(profile)
        assert merged.mcp_servers["jira"].command == "jira-mcp"
        assert not merged.mcp_servers["jira"].owner_only

    def test_allowlist_has_per_server_wildcards(self, tmp_path: Path, isolate_home: Path) -> None:
        write_operator_config(isolate_home, {"google-workspace": {"command": "uvx"}})
        profile = inherit_operator_mcp(with_flag(profile_with(
            CLAUDE, tmp_path=tmp_path, mcp_servers={"jira": {"command": "jira-mcp"}},
        )))
        assert owner_mcp_tool_patterns(profile.mcp_servers) == ("mcp__google-workspace__*",)


def owner_profile(tmp_path: Path, primary: dict):
    from dataclasses import replace

    from slack_cli_agent.config.profile import McpServerSpec

    profile = profile_with(primary, tmp_path=tmp_path, mcp_servers={"jira": {"command": "jira-mcp"}})
    inherited = replace(McpServerSpec.from_dict("google-workspace", {"command": "uvx"}), owner_only=True)
    return replace(profile, mcp_servers={**profile.mcp_servers, "google-workspace": inherited})


OWNER_TOOLS = ToolSelection.allow(["Read", "mcp__google-workspace__*"])


class TestClaudeOwnerOnlyServers:
    def test_attached_only_to_owner_turns(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(owner_profile(tmp_path, CLAUDE), SETTINGS)
        owner = engine.build_command(request(trust_level=TrustLevel.OWNER, tools=OWNER_TOOLS))
        general = engine.build_command(request(trust_level=TrustLevel.GENERAL))
        # An allowlist turn attaches no server with zero allowed names (claude.py
        # _attached_mcp_servers), so an owner turn keeps only the owner-only server the
        # wildcard points at, and a non-owner turn with no MCP name gets no profile server.
        assert set(mcp_config(owner)) == {"google-workspace"}
        assert set(mcp_config(general)) == set()
        assert "--strict-mcp-config" in owner and "--strict-mcp-config" in general

    def test_wildcard_opens_server_in_owner_turn(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(owner_profile(tmp_path, CLAUDE), SETTINGS)
        cmd = engine.build_command(request(trust_level=TrustLevel.OWNER, tools=OWNER_TOOLS))
        # ToolSearch is a name the engine adds on turns with an MCP server attached.
        assert cmd[cmd.index("--allowedTools") + 1] == "Read,mcp__google-workspace__*,ToolSearch"
        assert cmd[cmd.index("--disallowedTools") + 1] == "mcp__jira__*"

    def test_owner_server_absent_from_rejection_list_of_non_owner_turn(self, tmp_path: Path) -> None:
        """The server is not attached at all, so no deny pattern is needed to reveal the name."""
        engine = ClaudeEngine(owner_profile(tmp_path, CLAUDE), SETTINGS)
        cmd = engine.build_command(request(trust_level=TrustLevel.GENERAL))
        assert "google-workspace" not in cmd[cmd.index("--disallowedTools") + 1]


class TestOtherEnginesOwnerOnlyServers:
    def test_codex_loaded_only_on_owner_turn(self, tmp_path: Path) -> None:
        engine = CodexEngine(owner_profile(tmp_path, CODEX), SETTINGS)
        owner = " ".join(engine.build_command(request(trust_level=TrustLevel.OWNER, model="gpt-5.6-sol")))
        general = " ".join(engine.build_command(request(trust_level=TrustLevel.GENERAL, model="gpt-5.6-sol")))
        assert "mcp_servers.google-workspace." in owner
        assert "mcp_servers.google-workspace." not in general
        assert "mcp_servers.jira." in general

    def test_gemini_not_loaded_since_shared_as_file(self, tmp_path: Path) -> None:
        engine = GeminiEngine(owner_profile(tmp_path, GEMINI), SETTINGS)
        workdir = tmp_path / "work"
        engine._ensure_mcp_config_file(workdir, engine.profile.mcp_servers)
        written = json.loads((workdir / ".agents" / "mcp_config.json").read_text(encoding="utf-8"))
        assert set(written["mcpServers"]) == {"jira"}


class Test_assembly:
    def test_application_puts_server_wildcard_in_owner_tools(self, tmp_path: Path, isolate_home: Path) -> None:
        from test_application import FakeSlackClient, write_profile

        from slack_cli_agent.auth.principal import Principal
        from slack_cli_agent.core.application import Application

        write_operator_config(isolate_home, {"google-workspace": {"command": "uvx"}})
        profile = inherit_operator_mcp(write_profile(
            tmp_path, settings={"base_tools": ["Read"], "owner_tools": ["Write"], "inherit_operator_mcp": True},
        ))
        policy = Application(profile, FakeSlackClient()).tool_policy()
        owner = Principal(user_id="UOWNER", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)
        general = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)

        assert policy.tool_list_for(owner) == ("Read", "Write", "mcp__google-workspace__*")
        assert policy.tool_list_for(general) == ("Read",)

    def test_attaches_operator_server_when_cli_reads_profile(self, tmp_path: Path, isolate_home: Path) -> None:
        import argparse
        import io

        from slack_cli_agent import cli_base

        write_operator_config(isolate_home, {"google-workspace": {"command": "uvx"}})
        profile_dir = tmp_path / "profiles"
        profile_dir.mkdir()
        (profile_dir / "bot.json").write_text(json.dumps({
            "name": "bot", "primary_engine": CLAUDE, "owner_user_id": "U1", "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"), "settings": {"inherit_operator_mcp": True},
        }), encoding="utf-8")
        seen = {}

        class Probe(cli_base.ProfileAwareCommand):
            name = "probe"

            def add_command_arguments(self, parser) -> None:
                pass

            def execute_with_profile(self, profile, args, stdout) -> int:
                seen["servers"] = profile.mcp_servers
                return 0

        Probe().execute(argparse.Namespace(profile="bot", profile_dir=[str(profile_dir)]), io.StringIO())
        assert seen["servers"]["google-workspace"].owner_only
