"""Credential isolation for the engine child process.

Two independent options, both off by default:

* A file that holds the Claude subscription token. Its content becomes
  CLAUDE_CODE_OAUTH_TOKEN in the engine's environment only, so the bot process
  itself never has to carry the token in its own environment.
* A user the engine child runs as. The bot keeps its own identity (and so
  keeps reading its credentials file) while the engine and everything it
  spawns run unprivileged and cannot open that file.

The token value is never put in a log line or an error message.
"""

from __future__ import annotations

import os
import pwd
import shutil
import stat
import sys
from collections.abc import Mapping

from ..core.errors import ConfigError
from ..core.secrets import redact

OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
#: Environment fallback for the profile setting claude_oauth_token_file.
OAUTH_TOKEN_FILE_ENV = "CLAUDE_CODE_OAUTH_TOKEN_FILE"
#: Carries the run-as user from the runner to the spawn sites. A spawn site
#: removes it before the child starts, so the engine never sees it.
RUN_AS_ENV = "SCA_ENGINE_RUN_AS"
#: util-linux tool that switches uid/gid and then execs the command in place,
#: so the process id and process group stay the ones the spawn site holds.
SETPRIV_BIN = "setpriv"

# Anything readable by group or other. An 0400 file is stricter than 0600 and is accepted.
_SHARED_BITS = stat.S_IRWXG | stat.S_IRWXO
# A token is one short line; anything larger is not one.
_MAX_TOKEN_FILE_BYTES = 8 * 1024


def read_token_file(path: str) -> str:
    """The token held in `path`, or ConfigError. Nothing read from the file reaches a message."""
    shown = redact(path)
    if not os.path.isabs(path):
        raise ConfigError(f"OAuth 토큰 파일은 절대경로여야 한다 : {shown}")
    try:
        # O_NOFOLLOW plus fstat on the open descriptor, so the file cannot be
        # swapped for a symlink between a check and the read; O_NONBLOCK so a
        # FIFO does not hang the open.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ConfigError(f"OAuth 토큰 파일을 열지 못했다 : {shown} ({type(exc).__name__})") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError(f"OAuth 토큰 파일이 일반 파일이 아니다 : {shown}")
        if info.st_uid != os.getuid():
            raise ConfigError(f"OAuth 토큰 파일의 소유자가 현재 사용자가 아니다 : {shown}")
        if info.st_mode & _SHARED_BITS:
            raise ConfigError(
                f"OAuth 토큰 파일을 소유자 말고도 읽을 수 있다. 권한을 600 으로 바꿔라 : {shown}"
            )
        if info.st_size > _MAX_TOKEN_FILE_BYTES:
            raise ConfigError(f"OAuth 토큰 파일이 너무 크다 : {shown}")
        payload = os.read(fd, _MAX_TOKEN_FILE_BYTES + 1)
    finally:
        os.close(fd)
    try:
        token = payload.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise ConfigError(f"OAuth 토큰 파일을 읽지 못했다 : {shown} ({type(exc).__name__})") from exc
    if not token:
        raise ConfigError(f"OAuth 토큰 파일이 비어 있다 : {shown}")
    return token


def configured_token_file(setting: str, environ: Mapping[str, str]) -> str:
    """The profile setting, else the environment fallback; empty when neither names a file."""
    return setting.strip() or environ.get(OAUTH_TOKEN_FILE_ENV, "").strip()


def oauth_token_env(setting: str, environ: Mapping[str, str]) -> dict[str, str]:
    """CLAUDE_CODE_OAUTH_TOKEN from the configured file, or {} when none is configured.

    The result is merged into the source the engine policy filters, so only an
    engine whose policy allows the name receives it.
    """
    path = configured_token_file(setting, environ)
    return {OAUTH_TOKEN_ENV: read_token_file(path)} if path else {}


def run_as_env(user: str) -> dict[str, str]:
    """The marker the spawn sites turn into a uid/gid switch; {} when the option is off."""
    name = user.strip()
    return {RUN_AS_ENV: name} if name else {}


def run_as_problem(user: str) -> str:
    """Why `user` cannot be used as the engine identity here, or "" when it can."""
    if not sys.platform.startswith("linux"):
        return "엔진 실행 사용자 분리는 리눅스에서만 쓴다"
    if os.geteuid() != 0:
        return "봇이 root 가 아니라 엔진의 uid 를 바꿀 수 없다"
    try:
        pwd.getpwnam(user)
    except KeyError:
        return f"사용자 {user} 가 이 호스트에 없다"
    if shutil.which(SETPRIV_BIN) is None:
        return f"{SETPRIV_BIN} 를 찾지 못했다 (util-linux)"
    return ""


def launch_form(argv: list[str], env: Mapping[str, str] | None) -> tuple[list[str], dict[str, str] | None]:
    """The command and environment a spawn site hands to Popen.

    Without the run-as marker both come back unchanged. With it the marker is
    dropped from the environment and the command is prefixed so the child
    starts under that user's uid, gid and supplementary groups.
    """
    if env is None or RUN_AS_ENV not in env:
        return argv, None if env is None else dict(env)
    child_env = dict(env)
    user = child_env.pop(RUN_AS_ENV)
    problem = run_as_problem(user)
    if problem:
        raise ConfigError(f"엔진 실행 사용자를 바꾸지 못했다 : {problem}")
    entry = pwd.getpwnam(user)
    prefix = [
        shutil.which(SETPRIV_BIN) or SETPRIV_BIN,
        f"--reuid={entry.pw_uid}", f"--regid={entry.pw_gid}", "--init-groups", "--",
    ]
    return [*prefix, *argv], child_env
