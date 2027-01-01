"""PreToolUse guard: deny or rewrite a Bash scan that would touch all of
disk, all of the home directory, or a TCC-protected path under ~/Library.

A recursive search
(find/grep -r/rg/fd/du/ls -R/tree/...) rooted at /, /Users, the home
directory, or an unsafe path under ~/Library makes macOS pop a "wants to
access data from other apps" permission dialog that blocks the whole
process until a human clicks it -- fatal for a bot turn with nobody at the
keyboard. Rather than deny every such find outright, a find whose risky
roots can be excluded with `-prune` is rewritten to add the exclusion and
still runs; only a find wrapped in sudo/xargs/sh -c, or one using `-delete`
/`-d`/`-depth` (post-order traversal that -prune can't steer), is denied
outright. Non-find scanners (grep -r, rg, fd, du, ls -R, tree, ...) and any
command module directly opening a protected path (ls, cat, stat, cp,
sqlite3, ...) are denied rather than rewritten. Developer tool folders
(LIB_OPENABLE) may be opened by name; only walking them is denied.

Shell lines are split by guard/hookkit: quoted text and heredoc bodies are
not commands, and a relative path after ``cd`` is resolved against the
directory ``cd`` moved to. Never fails the tool call -- every path here ends
in exit 0.
"""

from __future__ import annotations

import os
import pwd
import re
import shlex
import subprocess
import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "scan_guard"

# Codex profiles override HOME with their private config directory. Using
# expanduser("~") then makes /Users/<account> look like an ordinary subtree
# and lets a real account-home scan bypass the guard.
HOME = pwd.getpwuid(os.getuid()).pw_dir
ENV_HOME = os.environ.get("HOME", HOME)
SCANNERS = {"find", "grep", "egrep", "rg", "fd", "du", "ls", "tree", "ag", "gfind"}
# Commands that only print or split their arguments as text and never open the
# path, so a protected path as an argument cannot pop a dialog.
STRING_ONLY = {"echo", "printf", "basename", "dirname"}
# Subdirectories under ~/Library that are not TCC-protected.
LIB_SAFE = ("LaunchAgents", "Logs", "Caches", "Preferences", "Python", "pnpm", "Fonts")

# Not TCC-protected either, but large enough that walking one holds the turn,
# so only naming a path inside is allowed.
LIB_OPENABLE = ("Developer", "MobileDevice", "Android")

# Home subdirectories macOS treats as a separate TCC service, so opening one
# directly (by any command, not just a recursive scan) can pop a dialog.
# Downloads is left out -- it is not one of the directories macOS gates.
TCC_HOME_DIRS = ("Desktop", "Documents", "Pictures", "Movies", "Music", ".Trash")

# Paths macOS does not gate for this bot, so neither a direct open nor a
# recursive scan rooted here can pop a dialog. Set per deployment as an
# os.pathsep-separated list.
TCC_EXEMPT_PATHS = tuple(
    os.path.normpath(os.path.expanduser(p))
    for p in os.environ.get("SCA_TCC_EXEMPT_PATHS", "").split(os.pathsep)
    if p.strip()
)


def norm(path: str) -> str:
    path = path.strip().strip("'\"")
    path = path.replace("${HOME}", ENV_HOME).replace("$HOME", ENV_HOME)
    if path == "~" or path.startswith("~/"):
        path = ENV_HOME + path[1:]
    if path.startswith("/"):
        # /Users/Shared/../<account> and /System/Volumes/Data/Users/... are
        # aliases for the same place.
        path = os.path.normpath(path)
        if path.startswith("/System/Volumes/Data/"):
            path = path[len("/System/Volumes/Data"):]
    return path.rstrip("/") or "/"


def protected(path: str) -> bool:
    """True when any command opening this path directly can pop a dialog."""
    p = norm(path)
    for exempt in TCC_EXEMPT_PATHS:
        if p == exempt or p.startswith(exempt + "/"):
            return False
    for d in TCC_HOME_DIRS:
        if p == f"{HOME}/{d}" or p.startswith(f"{HOME}/{d}/"):
            return True
    if any(p == f"{HOME}/Library/{d}" or p.startswith(f"{HOME}/Library/{d}/") for d in LIB_OPENABLE):
        return False
    r = risk(p)
    return bool(r and r[0] == "library" and r[1] < 0)


def risk(path: str) -> tuple[str, int] | None:
    """(kind, allowed maxdepth) when `path` is a risky scan root, else None."""
    if not path.strip().strip("'\""):
        return None
    p = norm(path)
    for exempt in TCC_EXEMPT_PATHS:
        if p == exempt or p.startswith(exempt + "/"):
            return None
    for d in TCC_HOME_DIRS:
        if p == f"{HOME}/{d}" or p.startswith(f"{HOME}/{d}/"):
            return ("library", -1)
    if p in ("/", "/System/Volumes/Data"):
        return ("root", 2)
    if p == "/Users":
        return ("users", 1)
    if p == HOME:
        return ("home", 1)
    lib = HOME + "/Library"
    if p == lib:
        return ("library", 0)
    if p.startswith(lib + "/"):
        sub = p[len(lib) + 1:].split("/")[0]
        if sub in LIB_SAFE:
            return None
        return ("library", -1)
    return None


def inner_shell_cmds(cmd: str) -> list[str]:
    """Commands inside `sh -c '...'`. Quoted, so not rewritten -- denied
    outright if risky."""
    return [m.group(2) for m in re.finditer(r"\b(?:sh|bash|zsh)\s+-l?c\s+(['\"])(.*?)\1", cmd, re.DOTALL)]


def _absolute(arg: str, cwd: str | None) -> str:
    """``.``, ``..`` and ``./x``-style arguments made absolute against
    ``cwd``. A bare word is left alone: for grep or rg it is the pattern."""
    if not cwd or not (arg in (".", "..") or arg.startswith(("./", "../"))):
        return arg
    return os.path.normpath(os.path.join(cwd, arg))


# Options that consume the next word, per search tool. An option missing here
# costs at most a false denial; a flag listed by mistake would hide a scan root.
_GREP_SHORT_VALUES = "ABCDdefm"
_GREP_LONG_VALUES = frozenset((
    "--after-context", "--before-context", "--devices", "--directories", "--exclude",
    "--exclude-dir", "--exclude-from", "--file", "--include", "--max-count", "--regexp",
))
_RG_SHORT_VALUES = "ABCEMTdefgjmrt"
_RG_LONG_VALUES = frozenset((
    "--after-context", "--before-context", "--color", "--colors", "--context", "--encoding",
    "--engine", "--file", "--glob", "--iglob", "--ignore-file", "--max-columns", "--max-count",
    "--max-depth", "--max-filesize", "--regexp", "--replace", "--sort", "--sortr", "--threads",
    "--type", "--type-add", "--type-clear", "--type-not",
))
_SEARCH_VALUES = {
    "grep": (_GREP_SHORT_VALUES, _GREP_LONG_VALUES),
    "egrep": (_GREP_SHORT_VALUES, _GREP_LONG_VALUES),
    "rg": (_RG_SHORT_VALUES, _RG_LONG_VALUES),
}
_PATTERN_OPTIONS = ("-e", "--regexp")
# With any of these the first positional argument is a path, not the pattern.
_NO_POSITIONAL_PATTERN = (*_PATTERN_OPTIONS, "-f", "--file", "--files", "--type-list")


def _search_option(arg: str, short_values: str, long_values: frozenset[str]) -> tuple[str, bool]:
    """(option name, whether its value is the next word). For a short cluster
    the name is the letter that takes a value, if any."""
    if arg.startswith("--"):
        name, has_value, _ = arg.partition("=")
        # getopt_long accepts any unambiguous abbreviation.
        if len(name) > len("--re") and "--regexp".startswith(name):
            name = "--regexp"
        return name, not has_value and name in long_values
    for position, letter in enumerate(arg[1:], start=1):
        if letter in short_values:
            return f"-{letter}", position == len(arg) - 1
    return arg, False


def _search_args(prog: str, args: list[str]) -> tuple[set[int], list[str]]:
    """(indexes of ``args`` that hold a pattern, path arguments) of a grep or
    rg call."""
    short_values, long_values = _SEARCH_VALUES[prog]
    patterns: set[int] = set()
    positional: list[int] = []
    positional_pattern = True
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            positional.extend(range(index + 1, len(args)))
            break
        if not arg.startswith("-") or arg == "-":
            positional.append(index)
            index += 1
            continue
        name, takes_next = _search_option(arg, short_values, long_values)
        if name in _NO_POSITIONAL_PATTERN:
            positional_pattern = False
        index += takes_next
        if name in _PATTERN_OPTIONS:
            patterns.add(index)
        index += 1
    if positional_pattern and positional:
        patterns.add(positional.pop(0))
    return patterns, [args[i] for i in positional]


def _opened_protected_path(prog: str, args: list[str], patterns: set[int]) -> str | None:
    """The protected path a command opens directly, recursive or not."""
    if prog in STRING_ONLY:
        return None
    previous = ""
    for index, arg in enumerate(args):
        skip = previous in (
            "-path", "-ipath", "-wholename", "-not", "!", "--exclude-dir",
            "--exclude", "-g", "--glob", "--ignore",
        )
        previous = arg
        if skip or index in patterns or arg.startswith(("--exclude", "--glob=!", "-g!")):
            continue
        for piece in re.split(r"[=:]", arg):
            if piece.startswith(("/", "~", "$HOME", "${HOME}")) and protected(piece):
                return norm(piece)
    return None


def check_segment(seg: str, cwd: str | None = None) -> str | None:
    toks = hookkit.words(seg)
    i = 0
    while i < len(toks) and (
        re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[i])
        or toks[i] in (
            "sudo", "xargs", "command", "nice", "time", "timeout", "gtimeout",
            "(", "{", "!", "then", "do", "else", "exec", "sh", "bash", "zsh", "-c",
        )
    ):
        i += 1
        if i < len(toks) and toks[i - 1] in ("timeout", "gtimeout") and re.match(r"^\d", toks[i]):
            i += 1
    if i >= len(toks):
        return None
    prog = os.path.basename(toks[i])
    args = toks[i + 1:]
    patterns: set[int] = set()
    scan_args = args
    if prog in _SEARCH_VALUES:
        patterns, scan_args = _search_args(prog, args)
    # Even a non-recursive command (ls, cat, stat, cp, sqlite3, ...) can pop
    # a dialog if it opens a protected path directly.
    opened = _opened_protected_path(prog, args, patterns)
    if opened:
        return f"{prog} 가 보호 경로({opened})를 직접 연다"
    if prog not in SCANNERS:
        return None
    joined = " ".join(args)
    recursive = True
    if prog in ("grep", "egrep"):
        recursive = any(
            re.match(r"^-[A-Za-z]*[rR]", a) or a in ("--recursive", "--dereference-recursive")
            for a in args
        )
    if prog == "ls":
        recursive = any(re.match(r"^-[A-Za-z]*R", a) for a in args)
    if not recursive:
        return None
    maxdepth = None
    m = re.search(r"-(?:max-?depth|d)\s+(\d+)", joined) if prog in ("find", "gfind", "fd", "du", "tree") else None
    if prog == "tree":
        m = re.search(r"-L\s+(\d+)", joined) or m
    if m:
        maxdepth = int(m.group(1))
    prev = ""
    for a in scan_args:
        if prev in (
            "-path", "-ipath", "-wholename", "-name", "-iname", "-regex",
            "--exclude-dir", "--exclude", "-g", "--glob", "-E", "--ignore",
        ):
            prev = a
            continue
        prev = a
        if a.startswith("-") and a != "/":
            continue
        a = _absolute(a, cwd)
        r = risk(a)
        if not r:
            continue
        kind, allowed = r
        if kind == "library" and allowed < 0:
            return f"{prog} 가 ~/Library 의 보호 경로({norm(a)})를 훑는다"
        if maxdepth is not None and allowed >= 0 and maxdepth <= allowed:
            continue
        # Excluding Library avoids TCC prompts but not the cost of traversing
        # the rest of an account home, so it must not bypass the broad-scan guard.
        return f"{prog} 가 {norm(a)} 전체를 훑는다"
    return None


PRUNE_UNDER_HOME = ("Library", "Desktop", "Documents", "Downloads", "Pictures", "Movies", "Music", ".Trash")
PRUNE_ABS = ("/System/Volumes/Data", "/Volumes")
FIND_PRE_OPTS = {"-E", "-H", "-L", "-P", "-X", "-d", "-s", "-x", "-f"}
FIND_ACTIONS = {
    "-print", "-print0", "-exec", "-execdir", "-ok", "-okdir", "-ls", "-fprint",
    "-fls", "-fprint0", "-printf", "-delete",
}
WRAPPERS = ("sudo", "xargs", "sh", "bash", "zsh", "-c")
_REDIRECT_OP = re.compile(r"&>>?|<<<|<<-?|<>|<&|>>|>&|>\||[<>]")


def _word_end(text: str, start: int) -> int:
    """End of the shell word at ``start``: the next unquoted blank or redirection."""
    quote = ""
    i = start
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif c.isspace() or _REDIRECT_OP.match(text, i):
            break
        i += 1
    return min(i, len(text))


def split_redirections(segment: str) -> tuple[str, list[str]]:
    """``segment`` without its redirections, and each redirection as written,
    so quoting and expansions in the target survive a rewrite."""
    kept: list[str] = []
    redirections: list[str] = []
    copied = i = 0
    while i < len(segment):
        if segment[i].isspace():
            i += 1
            continue
        operator = _REDIRECT_OP.match(segment, i)
        if not operator:
            end = _word_end(segment, i)
            # Digits glued to an operator are its file descriptor.
            if not (segment[i:end].isdigit() and segment[end:end + 1] in ("<", ">")):
                i = end
                continue
            operator = _REDIRECT_OP.match(segment, end)
            assert operator
        target = operator.end()
        while target < len(segment) and segment[target] in " \t":
            target += 1
        end = _word_end(segment, target)
        kept.append(segment[copied:i])
        redirections.append(segment[i:end].strip())
        copied = i = end
    kept.append(segment[copied:])
    return " ".join(kept), redirections


def rewrite_find(seg: str, cwd: str | None) -> tuple[str, list[str]] | tuple[str, str] | None:
    """(new command, excluded roots) if find was rewritten, ("DENY", reason)
    if it must be denied outright, None if this segment isn't a risky find."""
    command, redirections = split_redirections(seg)
    try:
        toks = shlex.split(command, posix=True)
    except ValueError:
        return None
    i = 0
    wrapped = False
    pre_toks = (
        "command", "nice", "time", "timeout", "gtimeout", "(", "{", "!", "then", "do", "else", "exec",
        *WRAPPERS,
    )
    while i < len(toks) and (
        re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[i]) or toks[i] in pre_toks
    ):
        if toks[i] in WRAPPERS:
            wrapped = True
        i += 1
        if i < len(toks) and toks[i - 1] in ("timeout", "gtimeout") and re.match(r"^\d", toks[i]):
            i += 1
    if i >= len(toks) or os.path.basename(toks[i]) not in ("find", "gfind"):
        return None
    prefix, prog = toks[:i], toks[i]
    j = i + 1
    pre = []
    while j < len(toks) and toks[j] in FIND_PRE_OPTS:
        pre.append(toks[j])
        j += 1
        if pre[-1] == "-f" and j < len(toks):
            pre.append(toks[j])
            j += 1
    paths = []
    while j < len(toks) and not (toks[j].startswith("-") or toks[j] in ("(", "!", ")")):
        paths.append(toks[j])
        j += 1
    expr = toks[j:]
    tail: list[str] = []
    opened = sum(1 for t in toks[:i] if t in ("(", "{"))
    while expr and opened and expr[-1] in (")", "}"):
        opened -= 1
        tail.insert(0, expr.pop())
    resolved = []
    hit = False
    md = re.search(r"-maxdepth\s+(\d+)", " ".join(expr))
    for pth in paths:
        n = norm(pth)
        if not n.startswith("/"):
            if not cwd:
                continue
            n = os.path.normpath(os.path.join(cwd, n))
        r = risk(n)
        if r and r[0] == "library" and r[1] < 0:
            return ("DENY", f"find 가 ~/Library 의 보호 경로({n})를 직접 훑는다. 이 경로는 사람에게 허용 창을 띄운다")
        if r and r[0] in ("root", "users", "home") and not (md and int(md.group(1)) <= r[1]):
            hit = True
        resolved.append(n)
    if not hit:
        return None
    if wrapped:
        return (
            "DENY",
            ("sudo, xargs, sh -c 로 감싼 find 가 전체를 훑는다. "
             "감싸지 말고 find 를 직접 부르면 보호 경로를 빼고 실행된다"),
        )
    if "-delete" in expr or "-d" in pre or "-depth" in expr:
        return (
            "DENY",
            "-delete, -d, -depth 는 후위 순회라 보호 경로를 뺄 수 없다. 대상 디렉터리를 좁혀 다시 부른다",
        )
    excl = [f"{HOME}/{d}" for d in PRUNE_UNDER_HOME] + list(PRUNE_ABS)
    prune = ["("]
    for k, e in enumerate(excl):
        if k:
            prune.append("-o")
        prune += ["-path", e]
    prune += [")", "-prune", "-o"]
    has_action = any(t in FIND_ACTIONS for t in expr)
    body = (["(", *expr, ")"]) if expr else []
    if not has_action:
        body += ["-print"]
    find_call = shlex.join([prog, *pre, *resolved, *prune, *body])
    new = " ".join([*prefix, find_call, *tail, *redirections])
    return (new, excl)


def registered_hits(cmd: str) -> str:
    """Best-effort extra hint: where an installed-check-shaped lookup says a
    searched-for name already lives, read before waiting on the rewritten
    find. Silent no-op if the configured tool is missing or errors."""
    bin_path = os.environ.get(
        "SCAN_GUARD_INSTALLED_CHECK_BIN", str(Path(HOME) / ".local" / "bin" / "installed-check")
    )
    names = re.findall(r"-i?name\s+['\"]?([^'\"\s]+)", cmd)
    stems = []
    for n in names:
        stem = re.sub(r"\.[A-Za-z0-9]+$", "", n.replace("*", "").replace("?", ""))
        if len(stem) >= 3 and stem not in stems:
            stems.append(stem)
    out = []
    for stem in stems[:2]:
        try:
            result = subprocess.run(
                [bin_path, stem], capture_output=True, text=True, timeout=6, stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError, ValueError):  # a missing or failing tool is a no-op
            continue
        section = ""
        for line in result.stdout.splitlines():
            if line.startswith("-- "):
                section = line[3:]
                continue
            if line.startswith(("==", ">>")) or not line.strip():
                continue
            out.append(f"- [{section.split(' :')[0]}] {line.strip()[:220]}")
    return "\n".join(out[:12])


def deny_reason(reason: str) -> str:
    return (
        f"거부 : {reason}. 디스크 전체, 홈 전체, ~/Library 를 훑으면 macOS 가 '다른 앱의 데이터에 접근' 창을 띄우고 "
        "사람이 누를 때까지 봇이 멈추거나 수 분간 턴을 점유한다. 등록 설정과 코드 상수에서 위치를 역추적하고, "
        "그래도 없으면 후보 디렉터리를 하나씩 지정해 다시 찾는다. 실행 파일은 command -v <이름>, "
        "파이썬 패키지는 python -c 'import <모듈>; print(<모듈>.__file__)', 스킬은 "
        "~/.<봇>/skills/installed/<스킬>/SKILL.md 를 먼저 본다. 시뮬레이터에 설치된 앱의 위치는 "
        "xcrun simctl get_app_container <기기> <번들 ID> app, 설치 목록은 xcrun simctl listapps <기기> 로 본다."
    )


def _denied(reason: str) -> hookkit.GuardResult:
    return hookkit.GuardResult(deny=deny_reason(reason), rule_id="protected_scan")


def _check_bash(call: hookkit.Call) -> hookkit.GuardResult | None:
    tool_input = call.tool_input
    cmd = tool_input.get("command") or ""
    new_cmd, excluded = cmd, None
    session_dir = call.data.get("cwd") or os.getcwd()
    for inner in inner_shell_cmds(hookkit.strip_heredocs(cmd)):
        for inner_seg in hookkit.command_segments(inner, session_dir):
            if rewrite_find(inner_seg.text, inner_seg.cwd) or check_segment(inner_seg.text, inner_seg.cwd):
                return _denied(
                    "sh -c 로 감싼 명령이 전체를 훑는다. "
                    "감싸지 말고 find 를 직접 부르면 보호 경로를 빼고 실행된다"
                )
    for segment in hookkit.command_segments(cmd, session_dir):
        rw = rewrite_find(segment.text, segment.cwd)
        if rw and rw[0] == "DENY":
            return _denied(str(rw[1]))
        if rw:
            new_cmd = new_cmd.replace(segment.text.strip(), rw[0], 1)
            excluded = rw[1]
            continue
        reason = check_segment(segment.text, segment.cwd)
        if reason:
            return _denied(reason)
    if not excluded:
        return None
    note = (
        "find 가 macOS 허용 창을 띄우는 경로를 자동으로 뺐다 : " + ", ".join(excluded)
        + ". 이 경로 안의 결과는 없는 것이 아니라 조회하지 않은 것이다. 답에서 없다고 쓰지 않는다"
    )
    reg = registered_hits(cmd)
    if reg:
        note += (
            "\n등록 설정에서 먼저 찾은 위치 (installed-check). find 결과를 기다리기 전에 이것부터 본다. "
            "실행 중인 것은 등록 설정의 경로이고, find 가 찾는 다른 사본은 실행되지 않는 것일 수 있다 :\n"
            + reg
        )
    updated = dict(tool_input)
    updated["command"] = new_cmd
    return hookkit.GuardResult(context=note, updated_input=updated)


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    """The dispatcher runs this guard for Bash only; run alone it also
    judges the file and search tools."""
    tool = call.tool_name
    tool_input = call.tool_input
    if tool == "Bash":
        return _check_bash(call)
    if tool in ("Grep", "Glob"):
        path = tool_input.get("path")
        if path and risk(path):
            return _denied(f"{tool} 도구가 {norm(path)} 전체를 훑는다")
    elif tool in ("Read", "Edit", "Write", "NotebookEdit"):
        # A file tool reading ~/Library/Messages/chat.db directly can
        # also pop the dialog -- not just a recursive scan.
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        if path and protected(path):
            return _denied(f"{tool} 도구가 보호 경로({norm(path)})를 연다")
    return None


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
