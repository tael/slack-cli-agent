"""Context diet: MCP servers this turn cannot use are not attached to --mcp-config.

Observed through the server names in the --mcp-config JSON that build_command() makes and mcp_servers_attached of
footprint_for().
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import EngineRequest
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.tool_selection import ToolSelection

SERVERS = ("notion", "jira", "slack", "snowflake")


def _engine() -> ClaudeEngine:
    profile = Profile.from_dict({
        "name": "bot",
        "primary_engine": {"type": "claude", "binary": "/usr/bin/claude", "model": "m"},
        "owner_user_id": "U-OWNER",
        "troubleshoot_channel": "C-TROUBLE",
        "mcp_servers": {name: {"command": f"run-{name}"} for name in SERVERS},
    })
    return ClaudeEngine(profile, RuntimeSettings())


def _request(tmp_path: Path, tools: ToolSelection) -> EngineRequest:
    return EngineRequest(
        prompt="p", system_prompt="s", session_id="11111111-1111-1111-1111-111111111111",
        resume=False, model="m", effort="medium", workdir=tmp_path, tools=tools,
    )


def _attached(cmd: list[str]) -> set[str]:
    if "--mcp-config" not in cmd:
        return set()
    return set(json.loads(cmd[cmd.index("--mcp-config") + 1])["mcpServers"])


def test_unrestricted_turn_keeps_every_server(tmp_path):
    cmd = _engine().build_command(_request(tmp_path, ToolSelection.unrestricted()))
    assert _attached(cmd) == set(SERVERS)


def test_allowlist_drops_servers_it_never_names(tmp_path):
    tools = ToolSelection.allow(["Read", "mcp__jira__search", "mcp__slack__read_thread"])
    cmd = _engine().build_command(_request(tmp_path, tools))
    assert _attached(cmd) == {"jira", "slack"}


def test_bare_server_name_in_allowlist_keeps_that_server(tmp_path):
    tools = ToolSelection.allow(["Read", "notion"])
    cmd = _engine().build_command(_request(tmp_path, tools))
    assert _attached(cmd) == {"notion"}


def test_wildcard_server_keeps_all(tmp_path):
    tools = ToolSelection.allow(["Read", "mcp__*__*"])
    cmd = _engine().build_command(_request(tmp_path, tools))
    assert _attached(cmd) == set(SERVERS)


def test_partial_wildcard_matches_by_pattern(tmp_path):
    tools = ToolSelection.allow(["Read", "mcp__snow*__*"])
    cmd = _engine().build_command(_request(tmp_path, tools))
    assert _attached(cmd) == {"snowflake"}


def test_allowlist_without_mcp_names_attaches_nothing(tmp_path):
    tools = ToolSelection.allow(["Read", "Grep"])
    cmd = _engine().build_command(_request(tmp_path, tools))
    assert "--mcp-config" not in cmd
    # strict stays so servers from global settings do not slip in.
    assert "--strict-mcp-config" in cmd


def test_selection_narrows_unrestricted_turn(tmp_path):
    request = replace(
        _request(tmp_path, ToolSelection.unrestricted()),
        mcp_selection=frozenset({"slack", "snowflake", "unknown"}),
    )
    cmd = _engine().build_command(request)
    assert _attached(cmd) == {"slack", "snowflake"}


def test_selection_intersects_with_allowlist(tmp_path):
    tools = ToolSelection.allow(["mcp__jira__search", "mcp__slack__read_thread"])
    request = replace(_request(tmp_path, tools), mcp_selection=frozenset({"slack", "notion"}))
    cmd = _engine().build_command(request)
    assert _attached(cmd) == {"slack"}


def test_footprint_records_attached_count(tmp_path):
    engine = _engine()
    tools = ToolSelection.allow(["mcp__jira__search"])
    footprint = engine.footprint_for(_request(tmp_path, tools))
    assert footprint.mcp_servers_attached == 1
    assert footprint.as_audit_dict()["mcp_servers_attached"] == 1
    full = engine.footprint_for(_request(tmp_path, ToolSelection.unrestricted()))
    assert full.as_audit_dict()["mcp_servers_attached"] == len(SERVERS)


def _arg(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def test_turn_with_mcp_server_opened_attaches_toolsearch_to_defer_tool_definitions(tmp_path: Path) -> None:
    """Without ToolSearch in --tools, claude loads every MCP tool definition on each call.
    It is also put in the allow list so dontAsk does not block it."""
    cmd = _engine().build_command(
        _request(tmp_path, ToolSelection.allow(["Read", "mcp__notion__*"]))
    )
    assert _arg(cmd, "--tools").split(",") == ["Read", "ToolSearch"]
    assert "ToolSearch" in _arg(cmd, "--allowedTools").split(",")


def test_turn_with_mcp_server_closed_does_not_attach_toolsearch(tmp_path: Path) -> None:
    cmd = _engine().build_command(_request(tmp_path, ToolSelection.allow(["Read", "Grep"])))
    assert _arg(cmd, "--tools") == "Read,Grep"
    assert "ToolSearch" not in _arg(cmd, "--allowedTools")


def test_does_not_load_toolsearch_twice_if_already_allowed(tmp_path: Path) -> None:
    cmd = _engine().build_command(
        _request(tmp_path, ToolSelection.allow(["ToolSearch", "mcp__jira__*"]))
    )
    assert _arg(cmd, "--tools") == "ToolSearch"
    assert _arg(cmd, "--allowedTools").split(",").count("ToolSearch") == 1


def test_footprint_records_closed_tool_names(tmp_path):
    tools = ToolSelection.allow(["Read", "Bash(echo:*)", "mcp__jira__search"])
    audit = _engine().footprint_for(_request(tmp_path, tools)).as_audit_dict()
    assert audit["tools_builtin"] == ["Read", "Bash", "ToolSearch"]
    assert audit["tools_allowed"] == ["Read", "Bash(echo:*)", "mcp__jira__search", "ToolSearch"]


def test_footprint_marks_agent_presence_in_closed_set(tmp_path):
    closed = _engine().footprint_for(_request(tmp_path, ToolSelection.allow(["Read", "Grep"])))
    assert "Agent" not in closed.as_audit_dict()["tools_builtin"]
    opened = _engine().footprint_for(_request(tmp_path, ToolSelection.allow(["Read", "Agent"])))
    assert "Agent" in opened.as_audit_dict()["tools_builtin"]


def test_footprint_omits_tool_keys_when_turn_is_open(tmp_path):
    request = _request(tmp_path, ToolSelection.unrestricted())
    audit = _engine().footprint_for(request).as_audit_dict()
    assert not {"tools_builtin", "tools_allowed", "tools_disallowed"} & set(audit)


def test_footprint_forbidden_turn_records_only_denial(tmp_path):
    request = _request(tmp_path, ToolSelection.forbid_all())
    audit = _engine().footprint_for(request).as_audit_dict()
    assert audit["tools_disallowed"] == ["*"]
    assert "tools_builtin" not in audit
