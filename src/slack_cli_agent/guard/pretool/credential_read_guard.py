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
_INTERPRETERS = re.compile(r"^(?:python[\d.]*|node|perl|ruby|php|lua|sh|bash|zsh|dash|ksh|eval)$")

REASON = (
    MARKER + " 봇 자격 파일(credentials.json, .slack_*_token, .github_mcp_auth, .claude_oauth_token)과 "
    "/proc/<pid>/environ 은 읽지 않는다. 토큰은 값을 보지 않고도 쓸 수 있으니 이 값을 읽으려 하지 말고, "
    "봇 명령과 스킬 스크립트가 실행 안에서만 읽게 둔다. 존재 확인은 `ls`·`stat` 으로 한다"
)


def _state_dir(env: Mapping[str, str]) -> str:
    raw = (env.get("SCA_STATE_DIR") or "").strip()
    return os.path.realpath(os.path.expanduser(raw)) if raw else ""


def _secret_path(text: str, state_dir: str) -> bool:
    if _NAME_RE.search(text) or _ENVIRON_RE.search(text):
        return True
    if not text or "\n" in text:
        return False
    expanded = os.path.expanduser(text)
    if not os.path.isabs(expanded):
        return False
    real = os.path.realpath(expanded)
    if _NAME_RE.search(real) or _ENVIRON_RE.search(real):
        return True
    return bool(state_dir) and any(real == os.path.join(state_dir, n) for n in SECRET_NAMES)


def _tool_rule(tool_input: dict[str, object], state_dir: str) -> str | None:
    for key in ("file_path", "notebook_path", "path", "glob"):
        value = tool_input.get(key)
        if isinstance(value, str) and _secret_path(value, state_dir):
            return "credential_path_read"
    return None


def _positional(args: list[str]) -> list[str]:
    return [a for a in args if not a.startswith("-") or a == "-"]


def _file_args(base: str, args: list[str]) -> list[str]:
    plain = _positional(args)
    if not plain:
        return args
    if base in _PATTERN_FIRST:
        return [a for a in args if a is not plain[0]]
    if base == "cp" and len(plain) > 1:
        # The last operand is the destination: copying into the name is a write.
        return [a for a in args if a is not plain[-1]]
    return args


def _segment_rule(segment: str, state_dir: str) -> str | None:
    for match in _STDIN_RE.finditer(segment):
        if _secret_path(match.group(2).rstrip(")"), state_dir):
            return "credential_stdin_read"
    tokens = hookkit.words(segment)
    for i, token in enumerate(tokens):
        base = token.rsplit("/", 1)[-1]
        if base in _READ_CMDS and any(_secret_path(a, state_dir) for a in _file_args(base, tokens[i + 1:])):
            return "credential_read_command"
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
        rule = _tool_rule(call.tool_input, state_dir)
    elif call.tool_name == "Bash":
        rule = _bash_rule(str(call.tool_input.get("command") or ""), state_dir)
    else:
        return None
    return hookkit.GuardResult(deny=REASON, rule_id=rule) if rule else None


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
