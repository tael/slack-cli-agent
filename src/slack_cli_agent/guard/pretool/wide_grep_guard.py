"""PreToolUse Bash guard: deny a recursive grep over a whole log root.

The bot state directory and the Claude session-record directory hold
gigabytes of logs and transcripts with very long lines. A recursive
``grep -r``/``rg`` rooted at either one runs past its ``timeout`` and holds
the worker for one to two minutes, while the answer is usually in one file
that the audit log or the session id already names.

Behaviour
- Deny ``grep``/``egrep``/``fgrep`` with a recursive flag, or ``rg``/``ag``,
  when a path operand is the state directory itself, ``~/.claude/projects``,
  or one directory directly under it. Relative operands are resolved after
  any ``cd`` on the line, and ``find <root> | xargs grep`` counts as a grep
  over that root.
- A non-recursive grep whose path operand is a glob over the session-record
  tree
  (``grep -l x "$D"/*.jsonl``, ``cd "$D" && grep -l x *.jsonl``) and
  ``find <root> -exec grep`` read the same files and are denied too.
- A subdirectory (``<state>/logs``), a single file, quoted text and heredoc
  bodies written to a file pass.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import fnmatch
import os
import re
import sys
from collections.abc import Mapping, Sequence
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
#: Options whose next word is their value, not a pattern or a path.
VALUE_OPTIONS = frozenset({
    "-e", "-f", "-A", "-B", "-C", "-m", "-d", "-D", "-g", "-t", "-T", "-j", "-M",
    "--regexp", "--file", "--include", "--exclude", "--exclude-dir", "--glob", "--iglob",
    "--type", "--type-not", "--max-count", "--context", "--after-context",
    "--before-context", "--directories", "--devices", "--threads", "--max-columns",
})
PATTERN_OPTIONS = frozenset({"-e", "-f", "--regexp", "--file"})
#: A value that stays one plain word when expanded back into the command.
PATH_VALUE = re.compile(r"^[A-Za-z0-9_./~+@%:,=-]+$")
GLOB_CHARS = frozenset("*?[")
#: Names a session-record glob has to match to reach the transcripts.
TRANSCRIPT_NAMES = ("0716c6e8-6a8d-4d43-a78f-a0b881413405.jsonl", "agent-a5c849d7bc8270711.jsonl")
SHELL_VAR = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")

REASON = (
    "[전체 기록 grep 차단] 상태 디렉터리나 세션 기록 디렉터리 전체를 grep -r·rg 로 훑지 않는다. "
    "용량이 크고 줄이 길어 한 번에 수십 초 이상 걸린다. audit.jsonl 의 session_id·시각으로 "
    "대상 파일을 먼저 정하고 그 파일만 연다. 여러 파일이면 logs 처럼 하위 디렉터리로 좁히거나 "
    "Grep 도구에 path 와 glob 을 준다."
)


def _home() -> str:
    return os.environ.get("HOME") or os.path.expanduser("~")


def wide_roots(env: Mapping[str, str]) -> tuple[set[str], str]:
    roots: set[str] = set()
    state = env.get(hookkit.STATE_DIR_ENV)
    if state:
        resolved = hookkit.resolve(state, None)
        if resolved:
            roots.add(os.path.realpath(resolved))
    projects = os.path.realpath(_home() + "/.claude/projects")
    roots.add(projects)
    return roots, projects


def _is_wide(path: str | None, roots: set[str], projects: str) -> bool:
    if path is None:
        return False
    real = os.path.realpath(path)
    if real in roots:
        return True
    return os.path.dirname(real) == projects and os.path.isdir(real)


def glob_base(path: str) -> str | None:
    """The directory above the first glob component of ``path``, or None
    when ``path`` has no glob."""
    parts = path.split("/")
    for index, part in enumerate(parts):
        if GLOB_CHARS & set(part):
            return "/".join(parts[:index]) or "/"
    return None


def _wide_glob(path: str | None, projects: str) -> bool:
    """A glob over the session-record tree; the state directory's top level
    holds a few small files, so a glob there passes."""
    base = glob_base(path) if path else None
    if base is None or path is None:
        return False
    name = os.path.basename(path)
    if not any(fnmatch.fnmatchcase(sample, name) for sample in TRANSCRIPT_NAMES):
        return False
    real = os.path.realpath(base)
    return real == projects or os.path.dirname(real) == projects


def _find_execs_grep(words: Sequence[str]) -> bool:
    for index, word in enumerate(words[:-1]):
        if word in ("-exec", "-execdir"):
            target = os.path.basename(words[index + 1])
            if target in GREPS or target in ALWAYS_RECURSIVE:
                return True
    return False


def expand_vars(word: str, known: Mapping[str, str]) -> str:
    """``$NAME`` and ``${NAME}`` replaced by values assigned earlier in the
    command, or HOME; unknown names stay as written."""
    def value(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        if name in known:
            return known[name]
        return _home() if name == "HOME" else match.group(0)

    return SHELL_VAR.sub(value, word)


def _remember_assignments(words: Sequence[str], known: dict[str, str]) -> None:
    """A segment of only assignments (``D=/x``, ``export D=/x``) sets shell
    variables the later segments read."""
    body = list(words[1:]) if words and words[0] in ("export", "local", "declare", "readonly") else list(words)
    if not body or not all(ASSIGNMENT.match(word) for word in body):
        return
    for word in body:
        name, _, raw = word.partition("=")
        value = expand_vars(raw, known)
        # Command substitutions, unknown variables and shell syntax are not paths this guard can resolve.
        if PATH_VALUE.match(value):
            known[name] = value


def _command_words(words: Sequence[str]) -> list[str]:
    i = 0
    while i < len(words):
        word = words[i]
        if ASSIGNMENT.match(word) or word in PREFIXES:
            i += 1
        elif word in TIMEOUTS:
            i += 1
            while i < len(words) and (words[i].startswith("-") or words[i][:1].isdigit()):
                i += 1
        elif os.path.basename(word) == "xargs":
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 1
        else:
            break
    return list(words[i:])


def _recursive(words: Sequence[str]) -> bool:
    head = os.path.basename(words[0])
    if head in ALWAYS_RECURSIVE:
        return True
    if head not in GREPS:
        return False
    for word in words[1:]:
        if word == "--":
            break
        if word in LONG_RECURSIVE:
            return True
        if word.startswith("-") and not word.startswith("--") and ("r" in word or "R" in word):
            return True
    return False


def search_paths(words: Sequence[str]) -> list[str]:
    """Path operands of a grep/rg command: everything but options, their
    values and the pattern."""
    operands: list[str] = []
    pattern_given = False
    i = 1
    options_done = False
    while i < len(words):
        word = words[i]
        i += 1
        if not options_done and word == "--":
            options_done = True
            continue
        if not options_done and word.startswith("-") and word != "-":
            name = word.split("=", 1)[0]
            if name in PATTERN_OPTIONS:
                pattern_given = True
            if name in VALUE_OPTIONS and "=" not in word:
                i += 1
            continue
        operands.append(word)
    return operands if pattern_given else operands[1:]


def _find_roots(words: Sequence[str]) -> list[str]:
    roots: list[str] = []
    for word in words[1:]:
        if word.startswith(("-", "(", "!")):
            break
        roots.append(word)
    return roots


def expand_command(command: str) -> str:
    """``command`` with the variables it assigns itself, and HOME, expanded
    after each assignment, so ``cd "$D"`` moves to the assigned directory."""
    known: dict[str, str] = {}
    parts: list[str] = []
    pos = 0
    for segment in hookkit.command_segments(command, None):
        start = command.find(segment.text, pos)
        if start < 0:
            continue
        before = dict(known)
        _remember_assignments(segment.words, known)
        if known != before:
            end = start + len(segment.text)
            parts.append(expand_vars(command[pos:end], before))
            pos = end
    parts.append(expand_vars(command[pos:], known))
    return "".join(parts)


def is_wide_grep(command: str, env: Mapping[str, str], cwd: str | None = None) -> bool:
    roots, projects = wide_roots(env)
    command = expand_command(command)
    segments = hookkit.command_segments(command, cwd)
    for inner in hookkit.inner_shell_cmds(command):
        segments.extend(hookkit.command_segments(inner, cwd))
    found_wide = False
    known: dict[str, str] = {}
    for segment in segments:
        _remember_assignments(segment.words, known)
        words = [expand_vars(word, known) for word in _command_words(segment.words)]
        if not words:
            continue
        head = os.path.basename(words[0])
        if head in ("find", "gfind"):
            wide_find = any(
                _is_wide(hookkit.resolve(r, segment.cwd), roots, projects) for r in _find_roots(words))
            if wide_find and _find_execs_grep(words):
                return True
            found_wide = found_wide or wide_find
            continue
        if head not in GREPS and head not in ALWAYS_RECURSIVE:
            continue
        prefix = segment.words[: len(segment.words) - len(words)]
        if found_wide and any(os.path.basename(w) == "xargs" for w in prefix):
            return True
        paths = [hookkit.resolve(p, segment.cwd) for p in search_paths(words)]
        if any(_wide_glob(p, projects) for p in paths):
            return True
        if _recursive(words) and any(_is_wide(p, roots, projects) for p in paths):
            return True
    return False


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name != "Bash":
        return None
    command = str(call.tool_input.get("command", ""))
    cwd = call.data.get("cwd")
    if not is_wide_grep(command, call.env, cwd if isinstance(cwd, str) else None):
        return None
    return hookkit.GuardResult(deny=REASON)


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
