"""PreToolUse guard: deny a lookup aimed inside vendored dependency code.

A virtualenv (`venv/lib/python3.14/site-packages/...`) and `node_modules`
hold third-party code the bot never owns. A search that wanders in there
reads a vendored file instead of the project's own source: the answer comes
from a copy nobody maintains here, and one directory can hold tens of
thousands of files, so the turn is spent reading them.

Denied: any tool call whose target path has a vendored directory segment
(`venv`, `.venv`, `site-packages`, `dist-packages`, `node_modules`, `.tox`,
`site-packages` inside any of them), and any Bash command naming such a path.

Allowed:

- the interpreter and tools a virtualenv exists for -- anything under its
  `bin/` or `Scripts/` (`.venv/bin/python -m pytest`,
  `source .venv/bin/activate`). The deny is about reading vendored source,
  not about running the environment.
- an argument that *excludes* the path (`--exclude-dir`, `--glob=!`, ...),
  so narrowing a scan is never what gets blocked.
- every call on a turn whose env sets `VENDOR_PATH_GUARD` to 0/false/off.

Runs for every tool (matcher ``*``), not just Bash: `Read`, `Grep` and
`Glob` reach a vendored path without a shell.

Standalone and import-free beyond the standard library. Never fails the tool
call -- every path here ends in exit 0. A denial is communicated through the
PreToolUse JSON on stdout.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

HOOK_SCRIPT = Path(__file__).resolve()

#: Directory names that hold code installed from elsewhere.
VENDOR_SEGMENTS = (
    "site-packages",
    "dist-packages",
    "node_modules",
    "venv",
    ".venv",
    ".tox",
    "site-python",
)

#: Subdirectories of a vendored tree that are there to be run, not read.
RUNNABLE_SEGMENTS = ("bin", "Scripts")

#: Start of the denial reason. The denied call's tool_result carries this
#: text, so a later guard or replay can tell which guard spoke.
MARKER = "[의존성 사본 경로]"

REASON = (
    MARKER + " {where} 는 설치된 의존성 사본이라 탐색 대상이 아니다. "
    "거기서 읽은 내용은 이 저장소가 관리하지 않는 복사본이고, 한 디렉터리에 파일이 수만 개라 "
    "턴을 전부 쓴다. 저장소의 소스와 설정에서 같은 것을 찾고, 설치된 패키지의 버전·배포 정보가 "
    "필요하면 `pip show`, `pip download` 없이 `importlib.metadata` 로 묻는다. "
    "가상환경의 실행 파일(`bin/`, `Scripts/`)은 그대로 쓸 수 있다."
)

#: Arguments whose value is an exclusion, not a target.
EXCLUDE_OPTS = (
    "--exclude-dir", "--exclude", "--exclude-from", "-g", "--glob", "--ignore",
    "--ignore-file", "-path", "-ipath", "-wholename", "-not", "!", "-E",
)

#: Tool input keys that name a path.
PATH_KEYS = ("file_path", "notebook_path", "path", "file", "directory")


def _segments(path: str) -> list[str]:
    cleaned = path.strip().strip("'\"")
    cleaned = cleaned.replace("${HOME}", "~").replace("$HOME", "~")
    return [seg for seg in cleaned.replace("\\", "/").split("/") if seg not in ("", ".")]


def vendored(path: str) -> str | None:
    """The vendored directory this path sits in, or None.

    A path that continues into the vendored tree's `bin/`/`Scripts/` is not
    reported: that is the environment being used, not read.
    """
    segments = _segments(path)
    for index, segment in enumerate(segments):
        if segment not in VENDOR_SEGMENTS:
            continue
        rest = segments[index + 1:]
        if rest and rest[0] in RUNNABLE_SEGMENTS:
            return None
        return segment
    return None


def _looks_like_path(token: str) -> bool:
    if token.startswith("-"):
        return False
    return "/" in token


def bash_hit(command: str) -> str | None:
    """The vendored directory a Bash command names, or None."""
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    previous = ""
    for token in tokens:
        skip = previous in EXCLUDE_OPTS
        previous = token
        if skip or token.startswith(("--exclude", "--glob=!", "-g!", "--ignore")):
            continue
        for piece in re.split(r"[=:,]", token):
            if not _looks_like_path(piece):
                continue
            hit = vendored(piece)
            if hit:
                return hit
    return None


def tool_hit(name: str, tool_input: dict[str, Any]) -> str | None:
    """The vendored directory this tool call targets, or None."""
    if name == "Bash":
        command = tool_input.get("command")
        return bash_hit(command) if isinstance(command, str) else None
    for key in PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            hit = vendored(value)
            if hit:
                return hit
    return None


def enabled(env: dict[str, str] | None = None) -> bool:
    raw = (env if env is not None else os.environ).get("VENDOR_PATH_GUARD", "1")
    return raw.strip().lower() not in ("0", "false", "off", "no")


def decide(data: dict[str, Any], env: dict[str, str] | None = None) -> str | None:
    if not enabled(env):
        return None
    name = str(data.get("tool_name") or "")
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    return tool_hit(name, tool_input)


def main(argv: list[str]) -> int:
    try:
        data = json.load(sys.stdin)
        hit = decide(data)
    except Exception:  # noqa: BLE001 - never fail the tool call
        return 0
    if not hit:
        return 0
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": REASON.format(where=hit),
        },
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
