"""PreToolUse Bash guard: deny a recursive grep over a whole log root.

The bot state directory and the Claude session-record directory hold
gigabytes of logs and transcripts with very long lines. A recursive
``grep -r``/``rg`` rooted at either one runs past its ``timeout`` and holds
the worker for one to two minutes, while the answer is usually in one file
that the audit log or the session id already names.

Behaviour
- Deny ``grep``/``egrep``/``fgrep`` with a recursive flag, or ``rg``/``ag``,
  when a path argument is the state directory itself, ``~/.claude/projects``,
  or one directory directly under it.
- A subdirectory (``<state>/logs``), a single file, quoted text and heredoc
  bodies written to a file pass.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "wide_grep_guard"

GREPS = frozenset({"grep", "egrep", "fgrep"})
ALWAYS_RECURSIVE = frozenset({"rg", "ag"})
PREFIXES = frozenset({"command", "nice", "time", "sudo", "exec", "!", "(", "{"})
TIMEOUTS = frozenset({"timeout", "gtimeout"})
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
LONG_RECURSIVE = frozenset({"--recursive", "--dereference-recursive", "--directories=recurse"})

REASON = (
    "[전체 기록 grep 차단] 상태 디렉터리나 세션 기록 디렉터리 전체를 grep -r 로 훑지 않는다. "
    "수 GB 이고 줄이 길어 1-2분씩 걸린다. audit.jsonl 의 session_id·시각으로 대상 파일을 먼저 정하고 "
    "그 파일만 연다. 여러 파일이면 logs 처럼 하위 디렉터리로 좁히거나 Grep 도구에 path 와 glob 을 준다."
)


def _home() -> str:
    return os.environ.get("HOME") or os.path.expanduser("~")


def _norm(path: str) -> str:
    home = _home()
    path = path.replace("${HOME}", home).replace("$HOME", home)
    if path == "~" or path.startswith("~/"):
        path = home + path[1:]
    return os.path.normpath(path) if path.startswith("/") else path


def wide_roots(env: dict[str, str]) -> tuple[set[str], str]:
    roots: set[str] = set()
    state = env.get(hookkit.STATE_DIR_ENV)
    if state:
        roots.add(_norm(state))
    projects = _norm("~/.claude/projects")
    roots.add(projects)
    return roots, projects


def _is_wide(path: str, roots: set[str], projects: str) -> bool:
    p = _norm(path)
    return p in roots or os.path.dirname(p) == projects


def _command_words(words: list[str]) -> list[str]:
    i = 0
    while i < len(words):
        word = words[i]
        if ASSIGNMENT.match(word) or word in PREFIXES:
            i += 1
        elif word in TIMEOUTS:
            i += 1
            while i < len(words) and (words[i].startswith("-") or words[i][:1].isdigit()):
                i += 1
        else:
            break
    return words[i:]


def _recursive(words: list[str]) -> bool:
    head = os.path.basename(words[0])
    if head in ALWAYS_RECURSIVE:
        return True
    if head not in GREPS:
        return False
    for word in words[1:]:
        if word in LONG_RECURSIVE:
            return True
        if word.startswith("-") and not word.startswith("--") and ("r" in word or "R" in word):
            return True
    return False


def is_wide_grep(command: str, env: dict[str, str]) -> bool:
    roots, projects = wide_roots(env)
    segments = hookkit.split_segments(command)
    for inner in hookkit.inner_shell_cmds(command):
        segments.extend(hookkit.split_segments(inner))
    for segment in segments:
        words = _command_words(hookkit.words(segment))
        if not words or not _recursive(words):
            continue
        if any(not w.startswith("-") and _is_wide(w, roots, projects) for w in words[1:]):
            return True
    return False


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name != "Bash":
        return None
    if not is_wide_grep(str(call.tool_input.get("command", "")), dict(os.environ)):
        return None
    return hookkit.GuardResult(deny=REASON)


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
