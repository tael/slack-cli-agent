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
resolved. Writes, `ls`, `stat` and `test -f` pass. String-built paths and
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

REASON = (
    MARKER + " 봇 자격 파일(credentials.json, .slack_*_token, .github_mcp_auth, .claude_oauth_token)과 "
    "/proc/<pid>/environ 은 읽지 않는다. 토큰은 값을 보지 않고도 쓸 수 있으니 이 값을 읽으려 하지 말고, "
    "봇 명령과 스킬 스크립트가 실행 안에서만 읽게 둔다. 존재 확인은 `ls`·`stat` 으로 한다"
)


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
        names_secret = not isinstance(pattern, str) or any(
            fnmatch.fnmatchcase(n, os.path.basename(pattern)) for n in SECRET_NAMES
        )
        if names_secret:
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
        operands = _file_args(base, tokens[i + 1:])
        if any(_secret_path(a, state_dir) for a in operands):
            return "credential_read_command"
        if _is_recursive(base, tokens[i + 1:]) and any(_covers_state_dir(a, state_dir) for a in operands if a != "-"):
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
    return hookkit.GuardResult(deny=REASON, rule_id=rule) if rule else None


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
