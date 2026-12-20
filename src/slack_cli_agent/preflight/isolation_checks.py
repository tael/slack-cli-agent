"""Checks for the engine's credential isolation options."""

from __future__ import annotations

import os
import pwd
import stat
import sys
from pathlib import Path
from typing import ClassVar

from ..config.settings import RuntimeSettings
from ..core.errors import ConfigError
from ..engine.isolation import configured_token_file, read_token_file, run_as_problem
from ..engine.mcp_credentials import minimal_credentials
from ..mcp.slack_readonly import CREDENTIALS_FILE_ENV
from .check import CheckResult, PreflightCheck, PreflightContext


def _settings_of(ctx: PreflightContext) -> RuntimeSettings:
    return RuntimeSettings().override(ctx.profile.settings_override)


class EngineIdentityCheck(PreflightCheck):
    """Judges which user the engine child will run as.

    With `engine_run_as` set, a host that cannot honor it fails boot: every
    turn would otherwise fail at spawn. With it unset, a root bot on Linux
    whose credentials file exists is warned, because the engine runs as the
    same user and can open that file (the read guard covers claude only).
    """

    name: ClassVar[str] = "engine_identity"

    def run(self, ctx: PreflightContext) -> CheckResult:
        user = _settings_of(ctx).engine_run_as.strip()
        if user:
            problem = run_as_problem(user)
            if problem:
                return CheckResult(ok=False, detail=f"settings.engine_run_as={user} : {problem}")
            return CheckResult(ok=True, detail=f"엔진을 {user} 사용자로 실행한다")
        credentials = ctx.profile.paths.credentials
        if sys.platform.startswith("linux") and os.geteuid() == 0 and credentials.is_file():
            return CheckResult(
                ok=False,
                detail=(
                    f"엔진이 root 로 실행되어 자격 파일을 읽을 수 있다 : {credentials} - "
                    "settings.engine_run_as 로 비특권 사용자를 지정한다"
                ),
                fatal=False,
            )
        return CheckResult(ok=True, detail="엔진 실행 사용자 점검 통과")


class OauthTokenFileCheck(PreflightCheck):
    """Reads the configured Claude token file once, so a bad path or mode stops boot, not each turn."""

    name: ClassVar[str] = "oauth_token_file"

    def run(self, ctx: PreflightContext) -> CheckResult:
        path = configured_token_file(_settings_of(ctx).claude_oauth_token_file, os.environ)
        if not path:
            return CheckResult(ok=True, detail="OAuth 토큰 파일을 쓰지 않는다")
        try:
            read_token_file(path)
        except ConfigError as exc:
            return CheckResult(ok=False, detail=str(exc))
        return CheckResult(ok=True, detail="OAuth 토큰 파일 점검 통과")


def _readable_by(info: os.stat_result, entry: pwd.struct_passwd) -> bool:
    """Whether the file's mode bits let `entry` read it; directory traversal is not judged."""
    if info.st_uid == entry.pw_uid:
        return bool(info.st_mode & stat.S_IRUSR)
    groups = set(os.getgrouplist(entry.pw_name, entry.pw_gid))
    if info.st_gid in groups:
        return bool(info.st_mode & stat.S_IRGRP)
    return bool(info.st_mode & stat.S_IROTH)


class McpEngineCredentialsCheck(PreflightCheck):
    """With `engine_run_as` set, judges what the engine's MCP servers can read.

    A server that names the Slack credentials file gets a minimal copy for every
    engine (engine/mcp_credentials.py), so the bot must be able to read the
    source and find a bot token in it. Any other env value naming a file the
    engine user cannot read has no such copy: the server would fail on it at run
    time on every engine. Both stop boot.
    """

    name: ClassVar[str] = "mcp_engine_credentials"

    def run(self, ctx: PreflightContext) -> CheckResult:
        user = _settings_of(ctx).engine_run_as.strip()
        if not user:
            return CheckResult(ok=True, detail="엔진 실행 사용자를 나누지 않아 점검하지 않는다")
        try:
            entry = pwd.getpwnam(user)
        except KeyError:
            return CheckResult(ok=True, detail="엔진 실행 사용자를 찾지 못해 engine_identity 가 먼저 막는다")
        unreadable: list[str] = []
        for name, spec in ctx.profile.mcp_servers.items():
            if spec.disabled:
                continue
            for key, value in spec.resolved_env().items():
                if key == CREDENTIALS_FILE_ENV:
                    problem = _source_problem(value)
                    if problem:
                        return CheckResult(ok=False, detail=f"MCP 서버 {name} 의 자격 파일 : {problem}")
                elif os.path.isabs(value) and os.path.isfile(value) and not _readable_by(os.stat(value), entry):
                    unreadable.append(f"{name}.{key}")
        if unreadable:
            return CheckResult(
                ok=False,
                detail=f"엔진 사용자 {user} 가 읽지 못하는 MCP env 경로 : {', '.join(unreadable)}",
            )
        return CheckResult(ok=True, detail="엔진 안 MCP 자격 점검 통과")


def _source_problem(value: str) -> str:
    """Why the credentials file at `value` cannot feed a minimal copy, or ''."""
    try:
        tokens = minimal_credentials(Path(value).expanduser())
    except ConfigError as exc:
        return str(exc)
    return "" if tokens.get("bot_token") else "bot_token 이 없다"
