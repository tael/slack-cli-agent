"""PreToolUse Bash guard: deny a recursive grep over a whole log root.

The bot state directory and the Claude session-record directory hold
gigabytes of logs and transcripts with very long lines. A recursive
``grep -r``/``rg`` rooted at either one runs past its ``timeout`` and holds
the worker for one to two minutes, while the answer is usually in one file
that the audit log or the session id already names.

Behaviour
- Deny ``grep``/``egrep``/``fgrep`` with a recursive flag, or ``rg``/``ag``,
  when a path operand is the state directory itself, ``~/.claude/projects``,
  one directory directly under it, ``/``, home, ``/tmp``, the macOS
  per-user temp tree or ``$TMPDIR``. Relative operands are resolved after
  any ``cd`` on the line, and ``find <root> | xargs grep`` counts as a grep
  over that root.
- A non-recursive grep whose path operand is a glob over the session-record
  tree
  (``grep -l x "$D"/*.jsonl``, ``cd "$D" && grep -l x *.jsonl``) and
  ``find <root> -exec grep`` read the same files and are denied too.
- ``find`` rooted at ``/`` or home is denied unless ``-maxdepth`` is 2 or
  less.
- Commands passed to ``ssh`` run on another host and are not judged.
- A subdirectory (``<state>/logs``), a single file, quoted text and heredoc
  bodies written to a file pass, as does a top-level ``find`` in the
  session-record tree whose ``-name`` cannot match a transcript.
- In the foreground, a recursive grep, or a ``find`` without ``-maxdepth`` 2
  or less, over a directory with more than ``CROWDED_SUBDIRS`` children is
  denied. ``find`` over home, temp and session-record trees is left to the
  rules above.
- A foreground ``du`` of the main loop over such a directory, or over every
  child of it, is denied too: later Bash calls of the same response wait for
  it. A worker's ``du`` and one over installed dependencies pass.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import os
import pwd
import re
import sys
from collections.abc import Mapping, Sequence
from itertools import pairwise
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
    from slack_cli_agent.guard.pretool.vendor_path_guard import VENDOR_SEGMENTS
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit
    from slack_cli_agent.guard.pretool.vendor_path_guard import VENDOR_SEGMENTS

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
SHELL_VAR = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")

REASON = (
    "[전체 기록 grep 차단] 상태 디렉터리, 세션 기록 디렉터리, /, 홈, /tmp, TMPDIR 전체를 "
    "grep -r·rg 로 훑지 않는다. /·홈·임시 디렉터리 전체 find 도 같다. "
    "용량이 크고 줄이 길어 한 번에 수십 초 이상 걸린다. audit.jsonl 의 session_id·시각으로 "
    "대상 파일을 먼저 정하고 그 파일만 연다. 여러 파일이면 logs 처럼 하위 디렉터리로 좁히거나 "
    "Grep 도구에 path 와 glob 을 준다."
)

#: Child directories above which a tree is too slow to search in the foreground.
CROWDED_SUBDIRS = 100
CROWDED_REASON = (
    "[전체 기록 grep 차단] {root} 는 하위 폴더가 {limit}개를 넘어 전체를 훑으면 Bash 제한 시간을 "
    "넘긴다. 먼저 `ls {root}` 로 이름을 보고 해당하는 하위 폴더만 검색한다. 전체를 꼭 "
    "읽어야 하면 요청에 붙은 백그라운드 명령 블록(watch-out 의 nohup)으로 돌린다. 도구에 "
    "run_in_background 가 있으면 그것으로 띄운다. find 로 이름만 볼 때는 -maxdepth 2 이하면 된다."
)
DU_REASON = (
    "[큰 폴더 용량 조회] {root} 는 하위 폴더가 {limit}개를 넘어 전경 du 로 전체 크기를 재면 1-2분이 "
    "걸리고, 같은 응답에 낸 뒤 호출도 그동안 시작하지 못한다. 이 du 만 요청에 붙은 백그라운드 명령 "
    "블록(watch-out 의 nohup)으로 돌려 결과 파일을 읽거나 작업자에게 맡기고, 나머지 명령은 du 를 빼고 "
    "다시 부른다. 볼 하위 폴더가 정해져 있으면 그 이름만 지정한 du 는 바로 돌려도 된다."
)
#: du options whose next word is their value.
DU_VALUE_OPTIONS = frozenset({"-d", "-B", "-I", "-t", "-X", "--max-depth", "--block-size", "--exclude", "--threshold"})
LOOP_WORDS = frozenset({"do", "then", "else"})


def _home() -> str:
    return os.environ.get("HOME") or os.path.expanduser("~")


#: Tree tops a recursive grep or a find never finishes on within the Bash
#: time limit: the filesystem root, the system temp tree and the macOS
#: per-user temp tree.
SYSTEM_ROOTS = ("/", "/tmp", "/private/tmp", "/var/folders", "/private/var/folders")
#: Env vars naming a temp directory the bot writes into.
TMP_ENVS = ("TMPDIR", "CLAUDE_CODE_TMPDIR")
#: A find over / or home passes only at this depth or less. A find over a
#: temp tree lists names without reading files, so it is left alone.
FIND_MAX_DEPTH = 2
#: Commands whose quoted arguments run on another host.
REMOTE_RUNNERS = frozenset({"ssh", "mosh"})


def system_roots(env: Mapping[str, str]) -> set[str]:
    """Filesystem root, temp trees and home: tops whose whole tree is too big
    to walk in one Bash call, for grep -r and plain find alike."""
    roots = {os.path.realpath(path) for path in SYSTEM_ROOTS}
    roots.add(os.path.realpath(_home()))
    for name in TMP_ENVS:
        value = env.get(name)
        if value:
            roots.add(os.path.realpath(value))
    return roots


def wide_roots(env: Mapping[str, str]) -> tuple[set[str], str]:
    roots: set[str] = system_roots(env)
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


def _find_left_alone(path: str, env: Mapping[str, str], projects: str) -> bool:
    """Trees the crowded rule does not judge for ``find``: temp and
    session-record trees hold few entries per folder, and home belongs to the
    depth rule and scan_guard."""
    real = os.path.realpath(path)
    if real == projects or os.path.dirname(real) == projects:
        return True
    account_home = os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
    return real == account_home or real in system_roots(env)


def _crowded_find_root(
    words: Sequence[str], roots: Sequence[str | None], env: Mapping[str, str], projects: str, background: bool,
) -> str | None:
    """The root a foreground ``find`` without a shallow ``-maxdepth`` walks too long."""
    if background or _find_depth_capped(words):
        return None
    return next((r for r in roots if r and not _find_left_alone(r, env, projects) and _is_crowded(r)), None)


def glob_base(path: str) -> str | None:
    """The directory above the first glob component of ``path``, or None
    when ``path`` has no glob."""
    parts = path.split("/")
    for index, part in enumerate(parts):
        if GLOB_CHARS & set(part):
            return "/".join(parts[:index]) or "/"
    return None


def _wide_glob_dir(path: str | None, projects: str) -> bool:
    """A glob root like ``~/.claude/projects/*`` that covers the session tree."""
    base = glob_base(path) if path else None
    return base is not None and os.path.realpath(base) == projects


GLOB_TOKEN = re.compile(r"\*|\?|\[[^\]]*\]")
ID_PIECE = re.compile(r"(?:agent-)?[0-9a-f-]*")
#: Leading id characters that pin a glob to about one session.
SPECIFIC_ID_CHARS = 6


def _may_name_transcripts(name: str) -> bool:
    """A glob that can match many ``<uuid>.jsonl`` or ``agent-<id>.jsonl``
    files: every literal piece fits those names, the last one ends like
    ``.jsonl``, and the leading id is too short to pick one session."""
    pieces = GLOB_TOKEN.split(name)
    if len(pieces) < 2:
        return False
    *head, last = pieces
    if not all(ID_PIECE.fullmatch(piece) for piece in head):
        return False
    if len(head[0].removeprefix("agent-").replace("-", "")) >= SPECIFIC_ID_CHARS:
        return False
    return last == "" or ".jsonl".endswith(last) or (
        last.endswith(".jsonl") and ID_PIECE.fullmatch(last[: -len(".jsonl")]) is not None)


def _wide_glob(path: str | None, projects: str) -> bool:
    """A glob over the session-record tree; the state directory's top level
    holds a few small files, so a glob there passes."""
    base = glob_base(path) if path else None
    if base is None or path is None:
        return False
    if not _may_name_transcripts(os.path.basename(path)):
        return False
    real = os.path.realpath(base)
    return real == projects or os.path.dirname(real) == projects


GREP_WORD = re.compile(r"(?:^|[\s;&|(/])(?:e|f)?grep(?=\s|$)|(?:^|[\s;&|(/])rg(?=\s|$)")


def _find_execs_grep(words: Sequence[str]) -> bool:
    """``-exec``/``-execdir`` whose command, wrappers like ``env`` and
    ``sh -c`` scripts included, runs grep or rg."""
    inside = False
    for word in words:
        if word in ("-exec", "-execdir", "-ok", "-okdir"):
            inside = True
        elif word in (";", "+"):
            inside = False
        elif inside and GREP_WORD.search(word):
            return True
    return False


def _find_depth_capped(words: Sequence[str]) -> bool:
    """``-maxdepth N`` with N at most FIND_MAX_DEPTH."""
    for index, word in enumerate(words[:-1]):
        if word == "-maxdepth" and words[index + 1].isdigit():
            return int(words[index + 1]) <= FIND_MAX_DEPTH
    return False


def _find_is_narrow(words: Sequence[str]) -> bool:
    """``-maxdepth 0`` or a literal ``-name`` picks one entry, not the tree."""
    for index, word in enumerate(words[:-1]):
        value = words[index + 1]
        if word == "-maxdepth" and value == "0":
            return True
        if word in ("-name", "-iname") and not GLOB_CHARS & set(value):
            return True
    return False


def _exec_commands(words: Sequence[str]) -> tuple[list[str], list[list[str]]]:
    """``find`` words split into its own predicates and each ``-exec`` command."""
    own: list[str] = []
    commands: list[list[str]] = []
    inside = False
    for word in words:
        if word in ("-exec", "-execdir", "-ok", "-okdir"):
            inside = True
            commands.append([])
        elif inside and word in (";", "+"):
            inside = False
        else:
            (commands[-1] if inside else own).append(word)
    return own, commands


def _find_reads_no_transcript(words: Sequence[str], roots: Sequence[str | None], projects: str) -> bool:
    """A top-level find whose names cannot match a transcript, grepping only
    what it found: the same files as ``grep x DIR/*.plan.steps.json``."""
    real = [os.path.realpath(r) for r in roots if r is not None]
    if len(real) != len(roots) or any(r != projects and os.path.dirname(r) != projects for r in real):
        return False
    own, commands = _exec_commands(words)
    if {"-o", "-or", "!", "-not", ","} & set(own):
        return False
    depths = [value for word, value in pairwise(own) if word == "-maxdepth"]
    names = [value for word, value in pairwise(own) if word in ("-name", "-iname")]
    if not depths or any(d not in ("0", "1") for d in depths):
        return False
    if not names or any(_may_name_transcripts(n.lower()) for n in names):
        return False
    return all(
        os.path.basename(c[0]) in GREPS and not _recursive(c) and search_paths(c) == ["{}"]
        for c in commands if c
    )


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
        if not options_done and word.startswith("--"):
            name = word.split("=", 1)[0]
            if name in PATTERN_OPTIONS:
                pattern_given = True
            if name in VALUE_OPTIONS and "=" not in word:
                i += 1
            continue
        if not options_done and word.startswith("-") and word != "-":
            given, takes_next = _short_cluster(word)
            pattern_given = pattern_given or given
            i += takes_next
            continue
        operands.append(word)
    return operands if pattern_given else operands[1:]


FIND_LEADING = re.compile(r"^-(?:[HLP]+|O\d|D\S*)$")


def _short_cluster(word: str) -> tuple[bool, int]:
    """(gives the pattern, words consumed after it) for ``-abc`` style
    options, where a value letter takes the rest of the word or the next one."""
    for index, letter in enumerate(word[1:], start=1):
        if "-" + letter in VALUE_OPTIONS:
            gives = "-" + letter in PATTERN_OPTIONS
            return gives, 1 if index == len(word) - 1 else 0
    return False, 0


def _find_roots(words: Sequence[str]) -> list[str]:
    roots: list[str] = []
    rest = list(words[1:])
    while rest and FIND_LEADING.match(rest[0]):
        rest.pop(0)
    for word in rest:
        if word.startswith(("-", "(", "!")):
            break
        roots.append(word)
    return roots


def expand_command(command: str, seed: Mapping[str, str] | None = None) -> str:
    """``command`` with the variables it assigns itself, and HOME, expanded
    after each assignment, so ``cd "$D"`` moves to the assigned directory."""
    known: dict[str, str] = dict(seed or {})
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


def _is_crowded(path: str | None) -> bool:
    if path is None:
        return False
    count = 0
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                count += entry.is_dir(follow_symlinks=False)
                if count > CROWDED_SUBDIRS:
                    return True
    except OSError:
        return False
    return False


def grep_verdict(command: str, env: Mapping[str, str], cwd: str | None = None,
                 background: bool = False) -> str | None:
    """The deny reason for ``command``, or None when it may run."""
    roots, projects = wide_roots(env)
    find_tops = {os.path.realpath("/"), os.path.realpath(_home())}
    tmp_vars = {name: env[name] for name in TMP_ENVS if env.get(name)}
    command = expand_command(command, tmp_vars)
    segments = hookkit.command_segments(command, cwd)
    remote = [" ".join(seg.words[1:]) for seg in segments
              if seg.words and os.path.basename(seg.words[0]) in REMOTE_RUNNERS]
    for inner in hookkit.inner_shell_cmds(command):
        if any(inner in text for text in remote):
            continue
        segments.extend(hookkit.command_segments(inner, cwd))
    found_wide = False
    crowded: str | None = None
    known: dict[str, str] = {}
    for segment in segments:
        _remember_assignments(segment.words, known)
        words = [expand_vars(word, known) for word in _command_words(segment.words)]
        if not words:
            continue
        head = os.path.basename(words[0])
        if head in ("find", "gfind"):
            find_roots = [hookkit.resolve(r, segment.cwd) for r in _find_roots(words)]
            wide_find = any(
                _is_wide(r, roots, projects) or _wide_glob_dir(r, projects) for r in find_roots)
            reads_transcripts = not (_find_is_narrow(words) or _find_reads_no_transcript(words, find_roots, projects))
            if wide_find and _find_execs_grep(words) and reads_transcripts:
                return REASON
            if any(r is not None and os.path.realpath(r) in find_tops for r in find_roots) \
                    and not _find_depth_capped(words):
                return REASON
            found_wide = found_wide or wide_find
            crowded = crowded or _crowded_find_root(words, find_roots, env, projects, background)
            continue
        if head not in GREPS and head not in ALWAYS_RECURSIVE:
            continue
        prefix = segment.words[: len(segment.words) - len(words)]
        if found_wide and any(os.path.basename(w) == "xargs" for w in prefix):
            return REASON
        paths = [hookkit.resolve(p, segment.cwd) for p in search_paths(words)]
        if any(_wide_glob(p, projects) for p in paths):
            return REASON
        if not _recursive(words):
            continue
        if any(_is_wide(p, roots, projects) for p in paths):
            return REASON
        if not background and crowded is None:
            crowded = next((p for p in paths if _is_crowded(p)), None)
    if crowded is None:
        return None
    return CROWDED_REASON.format(root=os.path.realpath(crowded), limit=CROWDED_SUBDIRS)


def _du_operands(words: Sequence[str]) -> list[str] | None:
    """Path operands of a ``du`` segment, or None when it runs no ``du`` or
    takes its paths from ``xargs``."""
    start = next((i for i, word in enumerate(words) if os.path.basename(word) == "du"), None)
    if start is None:
        return None
    lead = [word for word in words[:start] if word not in LOOP_WORDS and not re.match(r"-|\d", word)]
    if _command_words(lead) or any(os.path.basename(word) == "xargs" for word in lead):
        return None
    operands: list[str] = []
    previous = ""
    for word in words[start + 1:]:
        if not word.startswith("-") and previous not in DU_VALUE_OPTIONS and not re.match(r"[\d&]*[<>]", word):
            operands.append(word)
        previous = word
    return operands or ["."]


def _crowded_du_top(path: str | None) -> str | None:
    """The crowded directory that ``path``, or a glob for all its children, covers."""
    if path is None:
        return None
    top = path.rstrip("/") or "/"
    if os.path.basename(top) == "*":
        top = os.path.dirname(top)
    if set(top.split("/")) & set(VENDOR_SEGMENTS):
        return None
    return top if _is_crowded(top) else None


def crowded_du_root(command: str, cwd: str | None = None) -> str | None:
    """The crowded directory a ``du`` in ``command`` measures as a whole."""
    loops: dict[str, list[str | None]] = {}
    for segment in hookkit.command_segments(expand_command(command), cwd):
        words = segment.words
        if len(words) > 3 and words[0] == "for" and words[2] == "in":
            loops[words[1]] = [hookkit.resolve(word, segment.cwd) for word in words[3:]]
            continue
        for operand in _du_operands(words) or ():
            variable = SHELL_VAR.fullmatch(operand)
            name = (variable.group(1) or variable.group(2)) if variable else ""
            paths = loops[name] if name in loops else [hookkit.resolve(operand, segment.cwd)]
            top = next((found for path in paths if (found := _crowded_du_top(path))), None)
            if top:
                return top
    return None


def _du_reason(call: hookkit.Call, command: str, cwd: str | None) -> str | None:
    if call.tool_input.get("run_in_background") or call.data.get("agent_id"):
        return None
    root = crowded_du_root(command, cwd)
    return DU_REASON.format(root=os.path.realpath(root), limit=CROWDED_SUBDIRS) if root else None


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name != "Bash":
        return None
    command = str(call.tool_input.get("command", ""))
    raw_cwd = call.data.get("cwd")
    cwd = raw_cwd if isinstance(raw_cwd, str) else None
    reason = grep_verdict(command, call.env, cwd,
                          background=bool(call.tool_input.get("run_in_background")))
    if reason is not None:
        return hookkit.GuardResult(deny=reason, rule_id="wide_grep")
    reason = _du_reason(call, command, cwd)
    return hookkit.GuardResult(deny=reason, rule_id="wide_du") if reason else None


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
