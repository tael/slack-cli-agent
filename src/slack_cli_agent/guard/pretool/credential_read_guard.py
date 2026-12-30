"""PreToolUse guard: deny reading the bot's credential files and process environments.

The model runs as the same OS user as the bot, so file permissions cannot keep
it from printing a token into its own transcript. This guard denies, on every
turn:

* a Read, NotebookRead or Grep call whose target is `credentials.json`,
  `.slack_bot_token`, `.slack_app_token`, `.github_mcp_auth`,
  `.claude_oauth_token` or `/proc/<pid>/environ`;
* a Bash segment that names one of them and runs a reading command (cat, head,
  tail, less, strings, xxd, base64, cp from it, grep, curl, ...), feeds it with
  `<`, or an interpreter whose inline code or heredoc names it.

A path matches by file name and by `$SCA_STATE_DIR/<name>` after symlinks are
resolved. Writes, `ls`, `stat`, `test -f` and `rg --files` pass. A search over
the state dir passes only when its globs select files and none of them can
select a credential file; an excluding glob alone does not narrow it. String-built paths and
scripts that open the file themselves are not seen here. Never fails the tool
call -- every path here ends in exit 0.
"""

from __future__ import annotations

import fnmatch
import glob
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "credential_read_guard"

MARKER = "[자격 파일 보호]"

SECRET_NAMES = (
    "credentials.json",
    ".slack_bot_token",
    ".slack_app_token",
    ".github_mcp_auth",
    ".claude_oauth_token",
)
_NAME_ALT = "|".join(re.escape(n) for n in SECRET_NAMES)
# A name is a whole path component: `old_credentials.json` and `credentials.json.bak` do not match.
_NAME_RE = re.compile(rf"(?<![\w.-])(?:{_NAME_ALT})(?![\w.-])")
_ENVIRON_RE = re.compile(r"/proc/[^/\s'\"]+/environ(?![\w.-])")
_STDIN_RE = re.compile(r"(?<![<\d&])<(?![<(])\s*(['\"]?)(\S+)")

_READ_CMDS = frozenset({
    "cat", "tac", "nl", "head", "tail", "less", "more", "most", "strings", "xxd", "hexdump", "hd", "od",
    "base64", "base32", "cp", "dd", "cut", "sort", "uniq", "paste", "fold", "fmt", "rev", "column",
    "jq", "yq", "diff", "bat", "view", "vi", "vim", "nano", "source",
    "grep", "egrep", "fgrep", "rg", "ag", "awk", "gawk", "sed",
    "curl", "wget", "scp", "rsync", "tar", "zip", "openssl",
})
#: Their first plain argument is a pattern or program text, not a file.
_PATTERN_FIRST = frozenset({"grep", "egrep", "fgrep", "rg", "ag", "awk", "gawk", "sed"})
#: Searching a directory reads every file under it without naming one.
_RECURSIVE_ALWAYS = frozenset({"rg", "ag", "tar", "zip", "rsync"})
_RECURSIVE_FLAGS = {"grep": "rR", "egrep": "rR", "fgrep": "rR", "cp": "rRa", "scp": "r"}
_GLOB_CHARS = frozenset("*?[")
_INTERPRETERS = re.compile(r"^(?:python[\d.]*|node|perl|ruby|php|lua|sh|bash|zsh|dash|ksh|eval)$")

#: rg options that take the next word, so a ``-g`` after them is their value.
_RG_TAKES_VALUE = re.compile(r"-\w*[efrABCmMjtTdE]|--(?!files$|hidden$|no-)[\w-]+")
_BRACES = re.compile(r"\{([^{}]*)\}")

REASON = (
    MARKER + " 봇 자격 파일(credentials.json, .slack_*_token, .github_mcp_auth, .claude_oauth_token)과 "
    "/proc/<pid>/environ 은 읽지 않는다. 토큰은 값을 보지 않고도 쓸 수 있으니 이 값을 읽으려 하지 말고, "
    "봇 명령과 스킬 스크립트가 실행 안에서만 읽게 둔다. 존재 확인은 `ls`·`stat` 으로 한다"
)
SEARCH_HINT = (
    ". 상태 디렉터리 전체와 그 안의 *.json 에는 자격 파일이 들어 있다. 찾는 파일이 있는 하위 디렉터리만 검색한다. "
    "Grep 은 path 를 $SCA_STATE_DIR/logs 처럼 좁히거나 glob 을 {logs,watch-out,responses}/** 로 쓰고, "
    "Bash 는 rg 패턴 $SCA_STATE_DIR/logs $SCA_STATE_DIR/watch-out 로 쓴다. 빼는 글롭(!이름)만으로는 통과하지 않는다. "
    "PR·이슈 상태는 이 디렉터리에 없으니 검색하지 않는다"
)
INTERPRETER_HINT = (
    ". 슬랙 스레드 답글은 slack-read 스킬의 thread 명령으로 읽는다. "
    "파일에 쓸 본문에 이 이름이 들어 있을 뿐이면 heredoc 대신 Write 로 저장한 뒤 실행한다"
)
_HINTS = {
    "credential_dir_search": SEARCH_HINT,
    "credential_read_command": SEARCH_HINT,
    "credential_interpreter_read": INTERPRETER_HINT,
}


def _state_dir(env: Mapping[str, str]) -> str:
    raw = (env.get("SCA_STATE_DIR") or "").strip()
    return os.path.realpath(os.path.expanduser(raw)) if raw else ""


def _expand_state_var(text: str, state_dir: str) -> str:
    if not state_dir:
        return text
    return text.replace("${SCA_STATE_DIR}", state_dir).replace("$SCA_STATE_DIR", state_dir)


def _glob_names_secret(text: str, state_dir: str) -> bool:
    """A wildcard path that can match a credential file in the state dir or on disk."""
    expanded = os.path.expanduser(_expand_state_var(text, state_dir))
    head, tail = os.path.split(expanded)
    if not _GLOB_CHARS & set(tail) and not _GLOB_CHARS & set(head):
        return False
    if state_dir and head and os.path.realpath(head) == state_dir and any(
        fnmatch.fnmatchcase(n, tail) for n in SECRET_NAMES
    ):
        return True
    return any(_NAME_RE.search(m) for m in glob.glob(expanded)[:200])


def _covers_state_dir(text: str, state_dir: str) -> bool:
    """True when the path is the state dir or a directory above it."""
    if not state_dir or not text or "\n" in text:
        return False
    real = os.path.realpath(os.path.expanduser(_expand_state_var(text, state_dir)))
    return state_dir == real or state_dir.startswith(real.rstrip("/") + "/")


def _split_globs(text: str) -> list[str]:
    """Split a Grep ``glob`` value at the spaces and commas outside braces."""
    globs = [""]
    depth = 0
    for char in text:
        if depth == 0 and (char == "," or char.isspace()):
            globs.append("")
            continue
        depth = max(depth + (char == "{") - (char == "}"), 0)
        globs[-1] += char
    return [g for g in globs if g]


def _expand_braces(pattern: str) -> list[str]:
    match = _BRACES.search(pattern)
    if match is None:
        return [pattern]
    head, tail = pattern[:match.start()], pattern[match.end():]
    return [p for part in match.group(1).split(",") for p in _expand_braces(head + part + tail)]


def _glob_selects(pattern: str, path: str) -> bool:
    """Whether a selecting glob can match ``path``, given relative to the search root. True when unsure."""
    if any(c in pattern for c in "\\[]{}") or pattern.endswith("/"):
        return True
    target = path if "/" in pattern else os.path.basename(path)
    regex = re.escape(pattern.lstrip("/")).replace(r"\*\*/", "(?:.*/)?").replace(r"\*", ".*").replace(r"\?", ".")
    return re.fullmatch(regex, target, re.IGNORECASE) is not None


def _globs_reach_secret(globs: list[str], root: str, state_dir: str) -> bool:
    """Whether a search of ``root`` narrowed by ``globs`` can still read a credential file."""
    selecting = [p for g in globs if not g.startswith("!") for p in _expand_braces(g)]
    if not selecting:
        return True
    real = os.path.realpath(os.path.expanduser(_expand_state_var(root, state_dir)))
    secrets = [os.path.relpath(os.path.join(state_dir, n), real) for n in SECRET_NAMES]
    return any(_glob_selects(p, s) for p in selecting for s in secrets)


def _rg_globs(args: list[str]) -> list[str]:
    globs = []
    for i, arg in enumerate(args):
        if i and _RG_TAKES_VALUE.fullmatch(args[i - 1]):
            continue
        name, equals, value = arg.partition("=")
        if arg in ("-g", "--glob", "--iglob"):
            globs.extend(args[i + 1:i + 2])
        elif equals and name in ("--glob", "--iglob"):
            globs.append(value)
    # rg reads a glob with a slash from its own directory, not from the searched one.
    return ["*" if "/" in g and not g.startswith("!") else g for g in globs]


def _secret_path(text: str, state_dir: str) -> bool:
    if _NAME_RE.search(text) or _ENVIRON_RE.search(text):
        return True
    if not text or "\n" in text:
        return False
    if _glob_names_secret(text, state_dir):
        return True
    expanded = os.path.expanduser(text)
    if not os.path.isabs(expanded):
        return False
    real = os.path.realpath(expanded)
    if _NAME_RE.search(real) or _ENVIRON_RE.search(real):
        return True
    return bool(state_dir) and any(real == os.path.join(state_dir, n) for n in SECRET_NAMES)


def _tool_rule(tool_name: str, tool_input: dict[str, object], state_dir: str) -> str | None:
    for key in ("file_path", "notebook_path", "path", "glob"):
        value = tool_input.get(key)
        if isinstance(value, str) and _secret_path(value, state_dir):
            return "credential_path_read"
    path = tool_input.get("path")
    if tool_name == "Grep" and isinstance(path, str) and _covers_state_dir(path, state_dir):
        pattern = tool_input.get("glob")
        globs = _split_globs(pattern) if isinstance(pattern, str) else []
        if _globs_reach_secret(globs, path, state_dir):
            return "credential_dir_search"
    return None


def _positional(args: list[str]) -> list[str]:
    return [a for a in args if not a.startswith("-") or a == "-"]


def _short_cluster(arg: str) -> str:
    return arg[1:] if arg.startswith("-") and not arg.startswith("--") else ""


def _pattern_given_by_option(args: list[str]) -> bool:
    """`-e PAT`, `-ePAT`, `-f FILE` and their long forms name the pattern, so no operand is one."""
    for a in args:
        if a.startswith(("--regexp", "--file", "--expression")):
            return True
        if any(c in "ef" for c in _short_cluster(a)):
            return True
    return False


def _has_target_dir_option(args: list[str]) -> bool:
    return any(a.startswith("--target-directory") or "t" in _short_cluster(a) for a in args)


def _file_args(base: str, args: list[str]) -> list[str]:
    plain = _positional(args)
    if not plain:
        return args
    if base in _PATTERN_FIRST and not _pattern_given_by_option(args):
        return [a for a in args if a is not plain[0]]
    if base == "cp" and len(plain) > 1 and not _has_target_dir_option(args):
        # The last operand is the destination: copying into the name is a write.
        return [a for a in args if a is not plain[-1]]
    return args


def _is_recursive(base: str, args: list[str]) -> bool:
    if base in _RECURSIVE_ALWAYS:
        return True
    letters = _RECURSIVE_FLAGS.get(base, "")
    return any(a == "--recursive" or (letters and any(c in letters for c in _short_cluster(a))) for a in args)


def _segment_rule(segment: str, state_dir: str) -> str | None:
    for match in _STDIN_RE.finditer(segment):
        if _secret_path(match.group(2).rstrip(")"), state_dir):
            return "credential_stdin_read"
    tokens = hookkit.words(segment)
    for i, token in enumerate(tokens):
        base = token.rsplit("/", 1)[-1]
        if base not in _READ_CMDS:
            continue
        if base == "rg" and tokens[i + 1:i + 2] == ["--files"]:
            continue  # Lists names; opens nothing.
        operands = _file_args(base, tokens[i + 1:])
        if any(_secret_path(a, state_dir) for a in operands):
            return "credential_read_command"
        if not _is_recursive(base, tokens[i + 1:]):
            continue
        globs = _rg_globs(tokens[i + 1:]) if base == "rg" else []
        if any(
            _covers_state_dir(a, state_dir) and _globs_reach_secret(globs, a, state_dir)
            for a in operands if a != "-"
        ):
            return "credential_dir_search"
    return None


def _bash_rule(command: str, state_dir: str) -> str | None:
    names_secret = _NAME_RE.search(command) or _ENVIRON_RE.search(command)
    if names_secret and any(_INTERPRETERS.match(w.rsplit("/", 1)[-1]) for w in hookkit.words(command)):
        return "credential_interpreter_read"
    for segment in hookkit.split_segments(hookkit.strip_heredocs(command)):
        rule = _segment_rule(segment, state_dir)
        if rule is not None:
            return rule
    return None


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    state_dir = _state_dir(call.env)
    if call.tool_name in ("Read", "NotebookRead", "Grep"):
        rule = _tool_rule(call.tool_name, call.tool_input, state_dir)
    elif call.tool_name == "Bash":
        rule = _bash_rule(str(call.tool_input.get("command") or ""), state_dir)
    else:
        return None
    return hookkit.GuardResult(deny=REASON + _HINTS.get(rule, ""), rule_id=rule) if rule else None


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
