"""PreToolUse guard: deny a Bash scan that would touch all of disk, all of
the home directory, or a TCC-protected path under ~/Library.

A recursive search
(find/grep -r/rg/fd/du/ls -R/tree/...) rooted at /, /Users, the home
directory, or an unsafe path under ~/Library makes macOS pop a "wants to
access data from other apps" permission dialog that blocks the whole
process until a human clicks it -- fatal for a bot turn with nobody at the
keyboard, and such a scan can also run until the tool timeout. Every such
scan, find included, is denied and never rewritten; a find within its
allowed -maxdepth passes. Any command directly opening a protected path
(ls, cat, stat, cp, sqlite3, ...) is denied too.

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
# Subdirectories under ~/Library that are not TCC-protected.
LIB_SAFE = ("LaunchAgents", "Logs", "Caches", "Preferences", "Python", "pnpm", "Fonts")

# Home subdirectories macOS treats as a separate TCC service, so opening one
# directly (by any command, not just a recursive scan) can pop a dialog.
# Downloads is left out -- it is not one of the directories macOS gates.
TCC_HOME_DIRS = ("Desktop", "Documents", "Pictures", "Movies", "Music", ".Trash")

# Directories commands may open directly (ls, cat, brctl, ...). Recursive
# scans rooted here are still judged by risk().
DIRECT_OPEN_ALLOWED = (
    f"{HOME}/Library/Mobile Documents/iCloud~md~obsidian/Documents/tael",
)


def norm(path: str) -> str:
    path = path.strip().strip("'\"")
    path = path.replace("${HOME}", ENV_HOME).replace("$HOME", ENV_HOME)
    if path == "~" or path.startswith("~/"):
        path = ENV_HOME + path[1:]
    if path.startswith("/"):
        # /Users/Shared/../taeil.kim and /System/Volumes/Data/Users/... are
        # aliases for the same place.
        path = os.path.normpath(path)
        if path.startswith("/System/Volumes/Data/"):
            path = path[len("/System/Volumes/Data"):]
    return path.rstrip("/") or "/"


def protected(path: str) -> bool:
    """True when any command opening this path directly can pop a dialog."""
    p = norm(path)
    for allowed in DIRECT_OPEN_ALLOWED:
        if p == allowed or p.startswith(allowed + "/"):
            return False
    for d in TCC_HOME_DIRS:
        if p == f"{HOME}/{d}" or p.startswith(f"{HOME}/{d}/"):
            return True
    r = risk(p)
    return bool(r and r[0] == "library" and r[1] < 0)


def risk(path: str) -> tuple[str, int] | None:
    """(kind, allowed maxdepth) when `path` is a risky scan root, else None."""
    p = norm(path)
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
    """Commands inside `sh -c '...'`. Denied outright if risky."""
    return [m.group(2) for m in re.finditer(r"\b(?:sh|bash|zsh)\s+-l?c\s+(['\"])(.*?)\1", cmd, re.DOTALL)]


def _absolute(arg: str, cwd: str | None) -> str:
    """``.``, ``..`` and ``./x``-style arguments made absolute against
    ``cwd``. A bare word is left alone: for grep or rg it is the pattern."""
    if not cwd or not (arg in (".", "..") or arg.startswith(("./", "../"))):
        return arg
    return os.path.normpath(os.path.join(cwd, arg))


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
    # Even a non-recursive command (ls, cat, stat, cp, sqlite3, ...) can pop
    # a dialog if it opens a protected path directly.
    prev_tok = ""
    for t in toks[i + 1:]:
        skip = prev_tok in (
            "-path", "-ipath", "-wholename", "-not", "!", "--exclude-dir",
            "--exclude", "-g", "--glob", "--ignore",
        )
        prev_tok = t
        if skip or t.startswith(("--exclude", "--glob=!", "-g!")):
            continue
        for piece in re.split(r"[=:]", t):
            if piece.startswith(("/", "~", "$HOME", "${HOME}")) and protected(piece):
                return f"{os.path.basename(toks[i])} 가 보호 경로({norm(piece)})를 직접 연다"
    prog = os.path.basename(toks[i])
    if prog not in SCANNERS:
        return None
    args = toks[i + 1:]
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
    for a in args:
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


FIND_PRE_OPTS = {"-E", "-H", "-L", "-P", "-X", "-d", "-s", "-x", "-f"}
WRAPPERS = ("sudo", "xargs", "sh", "bash", "zsh", "-c")


def check_find(seg: str, cwd: str | None, cmd: str = "") -> str | None:
    """Deny reason when this segment is a find that sweeps /, /Users or the
    home root without a small enough -maxdepth, else None. Relative roots are
    resolved against cwd."""
    try:
        toks = shlex.split(seg, posix=True)
    except ValueError:
        return None
    i = 0
    pre_toks = (
        "command", "nice", "time", "timeout", "gtimeout", "(", "{", "!", "then", "do", "else", "exec",
        *WRAPPERS,
    )
    while i < len(toks) and (
        re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[i]) or toks[i] in pre_toks
    ):
        i += 1
        if i < len(toks) and toks[i - 1] in ("timeout", "gtimeout") and re.match(r"^\d", toks[i]):
            i += 1
    if i >= len(toks) or os.path.basename(toks[i]) not in ("find", "gfind"):
        return None
    j = i + 1
    while j < len(toks) and toks[j] in FIND_PRE_OPTS:
        j += 1
        if toks[j - 1] == "-f" and j < len(toks):
            j += 1
    paths = []
    while j < len(toks) and not (toks[j].startswith("-") or toks[j] in ("(", "!", ")")):
        paths.append(toks[j])
        j += 1
    md = re.search(r"-maxdepth\s+(\d+)", " ".join(toks[j:]))
    for pth in paths:
        n = norm(pth)
        if not n.startswith("/"):
            if not cwd:
                continue
            n = os.path.normpath(os.path.join(cwd, n))
        r = risk(n)
        if r and r[0] == "library" and r[1] < 0:
            return f"find 가 ~/Library 의 보호 경로({n})를 직접 훑는다. 이 경로는 사람에게 허용 창을 띄운다"
        if r and r[0] in ("root", "users", "home") and not (md and int(md.group(1)) <= r[1]):
            reason = (
                f"find 가 {n} 전체를 훑는다. 디스크·홈 전체 find 는 금지다. "
                "등록 설정, 코드 상수, which, installed-check 로 위치를 찾고, "
                "없으면 후보 디렉터리를 하나씩 지정해 찾는다"
            )
            reg = registered_hits(cmd) if cmd else ""
            if reg:
                reason += "\n등록 설정에서 먼저 찾은 위치 (installed-check) :\n" + reg
            return reason
    return None


def registered_hits(cmd: str) -> str:
    """Best-effort extra hint: where an installed-check-shaped lookup says a
    searched-for name already lives, attached to a denied find. Silent no-op if the tool is missing or errors."""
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
        except Exception:  # noqa: BLE001 - a missing/failing tool is a no-op, not a guard failure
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
        "그래도 없으면 후보 디렉터리를 하나씩 지정해 다시 찾는다."
    )


def _denied(reason: str) -> hookkit.GuardResult:
    return hookkit.GuardResult(deny=deny_reason(reason))


def _check_bash(call: hookkit.Call) -> hookkit.GuardResult | None:
    cmd = call.tool_input.get("command") or ""
    session_dir = call.data.get("cwd") or os.getcwd()
    for inner in inner_shell_cmds(hookkit.strip_heredocs(cmd)):
        for inner_seg in hookkit.command_segments(inner, session_dir):
            if check_find(inner_seg.text, inner_seg.cwd) or check_segment(inner_seg.text, inner_seg.cwd):
                return _denied("sh -c 로 감싼 명령이 전체를 훑는다. 감싸지 말고 대상 디렉터리를 좁혀 직접 부른다")
    for segment in hookkit.command_segments(cmd, session_dir):
        reason = check_find(segment.text, segment.cwd, cmd) or check_segment(segment.text, segment.cwd)
        if reason:
            return _denied(reason)
    return None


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
