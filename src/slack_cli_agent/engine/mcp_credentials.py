"""A minimal Slack credentials file for an MCP server that runs inside the engine.

With `engine_run_as` set the engine child, and every MCP server it spawns, runs as
an unprivileged user that cannot open the bot's credentials file. The bot, still
root, reads that file, keeps only the tokens the read-only Slack server uses
(never the app token, which opens the Socket Mode connection) and writes them to
a file the engine user owns. The profile's path variable is pointed at that file
for the turn; the full credentials file stays root-only.

The file sits in a root-owned directory, so the engine user can read it but
cannot replace it or the directory. It is rewritten before every spawn, so a
rotated token is picked up on the next turn.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import pwd
import stat
from collections.abc import Mapping
from pathlib import Path

from ..config.profile import McpServerSpec, Profile
from ..core.errors import ConfigError
from ..core.secrets import redact
from ..mcp.slack_readonly import CREDENTIALS_FILE_ENV
from ..slack.credentials import CredentialResolver
from ..storage.atomic_file import write_text_atomic

#: Directory under the bot state root that holds the engine-readable copies.
MINIMAL_DIR_NAME = "mcp-credentials"
#: The only keys the read-only Slack server reads from a credentials file.
_KEYS = ("bot_token", "user_token", "user_cookie")


def minimal_credentials(source: Path) -> dict[str, str]:
    """The non-empty tokens of `source` that the read-only Slack server uses.

    `env={}` keeps this to the file: the bot's own environment tokens are not
    what the server would have read.
    """
    resolver = CredentialResolver(default_path=source, configured_path=source, env={})
    values = {
        "bot_token": resolver.bot_token(),
        "user_token": resolver.user_token(),
        "user_cookie": resolver.user_cookie(),
    }
    return {key: values[key] for key in _KEYS if values[key]}


def _check_directory(directory: Path) -> None:
    """Create `directory` if needed and refuse one that is a link or not ours."""
    directory.mkdir(mode=0o755, exist_ok=True)
    info = directory.lstat()
    shown = redact(str(directory))
    if not stat.S_ISDIR(info.st_mode):
        raise ConfigError(f"MCP 자격 사본 디렉터리가 디렉터리가 아니다 : {shown}")
    if info.st_uid != os.geteuid():
        raise ConfigError(f"MCP 자격 사본 디렉터리의 소유자가 봇이 아니다 : {shown}")
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        directory.chmod(0o755)


def write_minimal_file(directory: Path, name: str, content: Mapping[str, str], user: str) -> Path:
    """Write `content` as JSON to `directory/name.json`, owned by `user`, mode 0400.

    The file is staged, handed to `user` and then moved over the old one, so a
    reader never sees a half-written or root-owned file, and a planted link is
    replaced rather than followed.
    """
    try:
        entry = pwd.getpwnam(user)
    except KeyError as exc:
        raise ConfigError(f"사용자 {user} 가 이 호스트에 없다") from exc
    _check_directory(directory)
    target = directory / f"{name}.json"
    try:
        write_text_atomic(
            target, json.dumps(dict(content)), mode=0o400, parents=False, owner=(entry.pw_uid, entry.pw_gid),
        )
    except OSError as exc:
        raise ConfigError(f"MCP 자격 사본을 쓰지 못했다 : {type(exc).__name__}") from exc
    return target


def isolated_mcp_servers(profile: Profile, user: str) -> Mapping[str, McpServerSpec]:
    """The profile's MCP servers as the engine's child will run them under `user`.

    A server that names the Slack credentials file gets a path to a minimal
    copy `user` can read; every other server is returned as is. An empty `user`
    returns the profile's servers untouched. Each engine builds its MCP config
    from this one result, so the swap is not repeated per engine.
    """
    run_as = user.strip()
    if not run_as:
        return profile.mcp_servers
    servers: dict[str, McpServerSpec] = {}
    for name, spec in profile.mcp_servers.items():
        if spec.disabled or CREDENTIALS_FILE_ENV not in spec.env:
            servers[name] = spec
            continue
        source = Path(spec.resolved_env()[CREDENTIALS_FILE_ENV]).expanduser()
        file_name = hashlib.sha1(name.encode()).hexdigest()[:12]
        written = write_minimal_file(
            profile.paths.root / MINIMAL_DIR_NAME, file_name, minimal_credentials(source), run_as,
        )
        servers[name] = dataclasses.replace(spec, env={**spec.env, CREDENTIALS_FILE_ENV: str(written)})
    return servers
