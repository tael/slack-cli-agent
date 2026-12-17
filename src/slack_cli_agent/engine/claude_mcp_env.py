"""Moves MCP secrets out of claude's --mcp-config argument into process env.

An inline --mcp-config JSON is part of the command line, which every process on
the host can read. claude expands ${VAR} in the headers and env of an MCP
server entry, so the JSON carries only the variable name and the value rides in
the claude process env.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Mapping
from typing import Any

from ..config.profile import McpServerSpec

SECRET_ENV_PREFIX = "SCA_MCP_"


def claude_mcp_servers(
    mcp_servers: Mapping[str, McpServerSpec],
    *,
    can_act: bool = False,
    is_owner: bool = False,
    turn_context: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    servers: dict[str, Any] = {}
    for name, server in mcp_servers.items():
        if server.disabled or (server.owner_only and not is_owner):
            continue
        entry: dict[str, Any]
        if server.is_remote:
            entry = {"type": "http", "url": server.url}
            if server.headers:
                entry["headers"] = server.resolved_headers()
        else:
            entry = {"command": server.command}
            if server.args:
                entry["args"] = list(server.args)
            # turn_env rides on the static env: a read-only turn drops the gate
            # var entirely, which is how the server reads "no write this turn",
            # and the channel var drops when no channel token is in context.
            env = server.resolved_env()
            env.update(
                server.turn_env_for(
                    can_act=can_act, is_owner=is_owner, turn_context=turn_context
                )
            )
            if env:
                entry["env"] = env
            if server.cwd:
                entry["cwd"] = str(server.cwd)
        servers[name] = entry
    return servers


def _secret_var(server: str, section: str, key: str) -> str:
    digest = hashlib.sha1(f"{server}\0{section}\0{key}".encode()).hexdigest()[:12].upper()
    return f"{SECRET_ENV_PREFIX}{digest}"


def split_mcp_secrets(
    entries: Mapping[str, dict[str, Any]], specs: Mapping[str, McpServerSpec], only: Collection[str]
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Return the `only` entries with secret values replaced by ${VAR}, and VAR -> value.

    Every header and every env var the profile declares for a server is treated
    as a secret; the turn-scoped gate vars added at run time stay in the JSON.
    """
    masked_entries: dict[str, dict[str, Any]] = {}
    env: dict[str, str] = {}
    for name, entry in entries.items():
        if name not in only:
            continue
        entry = dict(entry)
        for section, declared in (("headers", specs[name].headers), ("env", specs[name].env)):
            if section not in entry:
                continue
            masked = dict(entry[section])
            for key in declared:
                if key in masked:
                    var = _secret_var(name, section, key)
                    env[var] = masked[key]
                    masked[key] = "${" + var + "}"
            entry[section] = masked
        masked_entries[name] = entry
    return masked_entries, env
