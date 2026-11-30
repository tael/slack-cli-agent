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

#: Token prefixes that start an exclusion in one word (`--exclude-dir=x`).
EXCLUDE_PREFIXES = ("--exclude", "--glob=!", "-g!", "--ignore", "-prune")

#: Tools that walk a tree with no recursion flag.
ALWAYS_RECURSIVE = frozenset({"rg", "ag", "find", "fd", "fdfind", "tree", "du"})

#: Tokens that end one command inside a shell line.
_OPERATORS = frozenset({"|", "||", "&", "&&", ";", ";;", "(", ")"})

#: How many child directories get their own children read.
MAX_SUBDIRS = 30

RECURSIVE_REASON = (
    MARKER + " {root} 아래에 의존성 트리({found})가 있는데 제외 인자 없이 재귀 탐색을 한다. "
    "결과에 설치된 패키지 사본이 섞여 턴을 쓴다. 제외 인자를 붙여 다시 부른다. "
    "예: `grep -rn 패턴 {root} --exclude-dir=venv --exclude-dir=.venv "
    "--exclude-dir=site-packages --exclude-dir=node_modules`, "
    "`rg 패턴 {root} --glob='!**/site-packages/**' --glob='!**/venv/**'`."
)

#: Tool input keys that name a path.
PATH_KEYS = ("file_path", "notebook_path", "path", "file", "directory")


def _segments(path: str) -> list[str]:
    cleaned = path.strip().strip("'\"")
    cleaned = cleaned.replace("${HOME}", "~").replace("$HOME", "~")
    return [seg for seg in cleaned.replace("\\", "/").split("/") if seg not in ("", ".")]


def _vendored_at(path: str) -> tuple[str, int] | None:
    """The vendored segment and its index in the path, or None."""
    segments = _segments(path)
    for index, segment in enumerate(segments):
        if segment not in VENDOR_SEGMENTS:
            continue
        rest = segments[index + 1:]
        if rest and rest[0] in RUNNABLE_SEGMENTS:
            return None
        return segment, index
    return None


def vendored(path: str) -> str | None:
    """The vendored directory this path sits in, or None.

    A path that continues into the vendored tree's `bin/`/`Scripts/` is not
    reported: that is the environment being used, not read.
    """
    found = _vendored_at(path)
    return found[0] if found else None


def _vendored_exists(path: str, index: int) -> bool:
    """Whether the path up to and including the vendored segment is on disk.

    The parent alone is not enough: a search pattern like `/venv/` has `/` as
    its parent, which always exists.
    """
    cleaned = path.strip().strip("'\"")
    cleaned = cleaned.replace("${HOME}", "~").replace("$HOME", "~")
    joined = "/".join(_segments(path)[:index + 1])
    if cleaned.replace("\\", "/").startswith("/"):
        joined = "/" + joined
    try:
        return os.path.exists(os.path.expanduser(joined))
    except OSError:
        return False


def _looks_like_path(token: str) -> bool:
    if token.startswith("-"):
        return False
    return "/" in token


def _split_command(command: str) -> list[str]:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        return list(lexer)
    except ValueError:
        return command.split()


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
            found = _vendored_at(piece)
            if found and _vendored_exists(piece, found[1]):
                return found[0]
    return None


def _is_recursive(tool: str, args: list[str]) -> bool:
    if tool in ALWAYS_RECURSIVE:
        return True
    if tool in ("grep", "egrep", "fgrep"):
        return any(
            arg == "--recursive" or arg == "--dereference-recursive"
            or (re.fullmatch(r"-[A-Za-z]+", arg) is not None and ("r" in arg or "R" in arg))
            for arg in args
        )
    if tool == "ls":
        return any(re.fullmatch(r"-[A-Za-z]+", arg) is not None and "R" in arg for arg in args)
    return False


def _has_exclusion(tokens: list[str], *, fd_style: bool) -> bool:
    for token in tokens:
        if token == "-E" and not fd_style:
            continue
        if token in EXCLUDE_OPTS or token.startswith(EXCLUDE_PREFIXES):
            return True
    return False


def _vendor_below(root: str) -> str | None:
    """A vendored directory one or two levels under root, or None.

    Reads root's children and, for the first MAX_SUBDIRS of them, their
    children. Any OSError counts as nothing found.
    """
    try:
        top = sorted(os.scandir(os.path.expanduser(root)), key=lambda e: e.name)
    except OSError:
        return None
    subdirs: list[str] = []
    for entry in top:
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        if entry.name in VENDOR_SEGMENTS:
            return entry.path
        if len(subdirs) < MAX_SUBDIRS:
            subdirs.append(entry.path)
    for sub in subdirs:
        try:
            for entry in os.scandir(sub):
                if entry.name in VENDOR_SEGMENTS and entry.is_dir():
                    return entry.path
        except OSError:
            continue
    return None


def recursive_hit(command: str) -> tuple[str, str] | None:
    """(searched directory, vendored directory under it), or None.

    Only explicit directory arguments are looked at: a bare `rg x` searches
    the working directory, which is the project itself.
    """
    tokens = _split_command(command)
    start = 0
    for end in range(len(tokens) + 1):
        if end < len(tokens) and tokens[end] not in _OPERATORS:
            continue
        segment = tokens[start:end]
        start = end + 1
        if not segment:
            continue
        tool = os.path.basename(segment[0])
        args = segment[1:]
        if not _is_recursive(tool, args):
            continue
        if _has_exclusion(args, fd_style=tool in ("fd", "fdfind")):
            continue
        for arg in args:
            if arg.startswith("-") or not arg:
                continue
            cleaned = arg.replace("${HOME}", "~").replace("$HOME", "~")
            found = _vendor_below(cleaned)
            if found:
                return arg, found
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
    hit = tool_hit(name, tool_input)
    if hit:
        return hit
    found = _recursive_for(name, tool_input)
    return found[1] if found else None


def _recursive_for(name: str, tool_input: dict[str, Any]) -> tuple[str, str] | None:
    command = tool_input.get("command")
    if name != "Bash" or not isinstance(command, str):
        return None
    return recursive_hit(command)


def deny_reason(data: dict[str, Any], env: dict[str, str] | None = None) -> str | None:
    """The full denial text for this call, or None to let it through."""
    if not enabled(env):
        return None
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    name = str(data.get("tool_name") or "")
    hit = tool_hit(name, tool_input)
    if hit:
        return REASON.format(where=hit)
    found = _recursive_for(name, tool_input)
    if found:
        return RECURSIVE_REASON.format(root=found[0], found=found[1])
    return None


def main(argv: list[str]) -> int:
    try:
        data = json.load(sys.stdin)
        reason = deny_reason(data)
    except Exception:  # noqa: BLE001 - never fail the tool call
        return 0
    if not reason:
        return 0
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
