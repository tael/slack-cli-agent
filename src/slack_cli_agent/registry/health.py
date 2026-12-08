"""Check one source once.

Three states; mixing them makes the success rate false.

    ok    checked and passed
    fail  checked and failed (non-zero exit, no command, timeout, missing path)
    skip  not checked (enabled=false, engine built-in tool). Not a failure

The health command runs without a shell (shlex split, only `~` in arguments is expanded to home).
For pipes or redirection, put them in a script file and name its path as health.
SOURCE.md is trusted operator input. Never feed external input into this command.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .sources import Source

BUILTIN_PREFIX = "builtin:"
DEFAULT_TIMEOUT_SEC = 10.0
_DETAIL_LIMIT = 120


@dataclass(frozen=True)
class HealthResult:
    name: str
    status: str  # ok | fail | skip
    detail: str


def _argv(command: str) -> list[str]:
    return [os.path.expanduser(token) for token in shlex.split(command)]


def _tail(text: str) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return lines[-1][:_DETAIL_LIMIT] if lines else ""


def _looks_like_path(access: str) -> bool:
    return access.startswith(("/", "~", "./"))


def _check_existence(source: Source) -> HealthResult:
    access = source.access
    if access.startswith(BUILTIN_PREFIX):
        return HealthResult(source.name, "skip", f"점검 수단 없음(내장 도구 {access[len(BUILTIN_PREFIX):]})")
    if _looks_like_path(access):
        # A path may contain spaces (iCloud vault), so try the whole string as a path first.
        # Otherwise it may be an absolute executable plus arguments, so check the first token.
        path = Path(os.path.expanduser(access))
        if path.exists():
            return HealthResult(source.name, "ok", f"경로 있음 {path}")
        try:
            first = _argv(access)[0]
        except (ValueError, IndexError):
            first = ""
        if " " in access and first and shutil.which(first):
            return HealthResult(source.name, "ok", f"실행파일 있음 {first}")
        return HealthResult(source.name, "fail", f"경로 없음 {path}")
    try:
        first = _argv(access)[0]
    except (ValueError, IndexError):
        return HealthResult(source.name, "fail", f"access 를 해석하지 못했다: {access[:40]!r}")
    found = shutil.which(first)
    if found:
        return HealthResult(source.name, "ok", f"실행파일 있음 {found}")
    return HealthResult(source.name, "fail", f"실행파일을 찾지 못했다: {first}")


def check_source(source: Source, *, timeout: float = DEFAULT_TIMEOUT_SEC) -> HealthResult:
    if not source.enabled:
        return HealthResult(source.name, "skip", "enabled=false")
    if not source.health:
        return _check_existence(source)
    try:
        argv = _argv(source.health)
        done = subprocess.run(  # SOURCE.md is trusted operator input; no shell
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        return HealthResult(source.name, "fail", f"시간 초과 {timeout:g}초")
    except FileNotFoundError:
        return HealthResult(source.name, "fail", f"명령을 찾지 못했다: {source.health.split()[0]}")
    except (OSError, ValueError) as exc:
        return HealthResult(source.name, "fail", f"실행하지 못했다: {exc}"[:_DETAIL_LIMIT])
    if done.returncode == 0:
        return HealthResult(source.name, "ok", "exit 0")
    extra = _tail(done.stderr) or _tail(done.stdout)
    return HealthResult(source.name, "fail", f"exit {done.returncode}" + (f": {extra}" if extra else ""))
