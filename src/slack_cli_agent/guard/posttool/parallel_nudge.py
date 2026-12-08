"""PostToolUse hook: break a run of one-at-a-time lookups inside a turn.

The rule "batch
independent lookups into one response" sits in the instructions already, but
as one line among hundreds the model does not recall it mid-investigation, so
the reminder is repeated at the moment it applies.

Behaviour
- After every tool call, read the tail of the transcript and group this
  request's assistant responses (one message id = one response).
- When NUDGE_EVERY responses in a row each made a single read-only call, add
  an ``additionalContext`` reminder. It repeats every NUDGE_EVERY more.
- Never blocks: some lookups really do need the previous result to decide the
  next one.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()

NUDGE_EVERY = 3

READ_TOOLS = frozenset({"Read", "Grep", "Glob", "WebFetch", "WebSearch", "ToolSearch"})
MCP_READ = re.compile(
    r"(query|search|get|list|read|fetch|history|replies|permalink|status|count)", re.IGNORECASE,
)
BASH_WRITE = re.compile(
    r"(restart|\brm\s|\bmv\s|git (commit|push)|-X\s*(POST|PUT|DELETE|PATCH)|>\s*[^&/]"
    # Signals, copies, in-place edits and scripted writes are not lookups.
    r"|\bkill\s|\bpkill\s|\bcp\s|\bsed\s+-i|\btee\s|\bmkdir\s|\btouch\s|\bchmod\s"
    r"|\blaunchctl\s|open\([^)]*['\"][wa]b?['\"]|\.write_text\(|\.write\("
    # Installs, environment setup, worktree setup and test runs are not lookups.
    r"|\bpip3?\s+install\b|\buv\s+(pip\s+install|add|sync|venv)\b|-m\s+(pip\s+install|venv|pytest)\b"
    r"|\b(npm|pnpm|yarn)\s+(install|i|ci|add)\b|\bbrew\s+install\b|(?:^|[;&|(]\s*|bin/)pytest\b|\bgit\s+worktree\s+add\b)"
)

#: Set when this turn's tool list has Agent or Task.
AGENT_DELEGATION_ENV = "AGENT_DELEGATION"

MESSAGE_HEAD = (
    "[병렬 점검] 조회를 하나씩 {run}번 연달아 불렀다. 응답 하나마다 왕복 시간이 더해진다. "
    "남은 조회를 지금 전부 적고, 앞 결과 없이도 부를 수 있는 것은 다음 응답에서 한꺼번에 부른다. "
    "같은 파일을 sed, grep 으로 조각내 읽는 중이면 Read 로 필요한 범위를 한 번에 읽는다. "
    "파일 여러 개, 로그와 설정, 여러 집계는 한 응답에 묶는다. "
)
#: Only where AGENT_DELEGATION is set.
MESSAGE_DELEGATION = "갈래가 둘 이상이면 Agent 를 한 응답에서 함께 띄운다. "
MESSAGE_TAIL = "앞 결과가 있어야 다음을 정할 수 있는 조회만 순서대로 둔다."
MESSAGE = MESSAGE_HEAD + MESSAGE_TAIL


def delegation_enabled(env: Any = None) -> bool:
    """AGENT_DELEGATION on: set and not "0". Absent or empty means off."""
    raw = (env if env is not None else os.environ).get(AGENT_DELEGATION_ENV, "")
    return str(raw).strip() not in ("", "0")


def build_message(run: int, delegation: bool = False) -> str:
    return (MESSAGE_HEAD + (MESSAGE_DELEGATION if delegation else "") + MESSAGE_TAIL).format(run=run)


def is_read(name: str, tool_input: dict[str, Any]) -> bool:
    if name in READ_TOOLS:
        return True
    if name.startswith("mcp__"):
        return bool(MCP_READ.search(name.split("__")[-1]))
    if name == "Bash":
        return not BASH_WRITE.search(str(tool_input.get("command", "")))
    return False


#: Commands that only set up, test or label a bundled shell line; not lookups.
_NOT_LOOKUP = frozenset({
    "cd", "pushd", "popd", "echo", "printf", "true", "false", ":", "export", "set", "unset",
    "sleep", "pwd", "date", "wait", "source", ".", "[", "[[", "test", "fi", "done", "esac",
    "}", ";;", "for", "case", "select", "function",
})
#: Shell keywords that may lead a command; the command after them is judged.
_LEADING_KEYWORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!", "{", "time"})
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_COMMENT_START = " \t\n;&|()"


def _sequential_commands(command: str) -> list[str]:
    """Commands of one shell line joined by ``;``, ``&&``, ``||``, ``&`` or a
    newline at the top level. A pipeline (``|``, ``|&``) stays one command,
    and so does anything inside quotes, parentheses or backticks. ``#``
    comments are dropped."""
    parts: list[str] = []
    start = 0
    depth = 0
    backtick = False
    quote = ""
    i = 0
    n = len(command)

    def cut(end: int) -> None:
        parts.append(command[start:end])

    while i < n:
        c = command[i]
        if quote:
            if c == "\\" and quote == '"':
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
            continue
        if c == "\\":
            i += 2
            continue
        if c == "#" and (i == 0 or command[i - 1] in _COMMENT_START):
            end = command.find("\n", i)
            end = n if end < 0 else end
            cut(i)
            start = i = end  # the newline, if any, still separates
            continue
        if c in "'\"":
            quote = c
        elif c == "`":
            backtick = not backtick
        elif c == "(":
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and not backtick and (c in ";\n&" or command.startswith("||", i)):
            if c == "&" and (command[i - 1:i] in (">", "<", "|") or command.startswith("&>", i)):
                i += 1  # 2>&1, &>file or |& -- not a separator
                continue
            cut(i)
            i += 2 if command.startswith(("&&", "||", ";;"), i) else 1
            start = i
            continue
        i += 1
    cut(n)
    return [p.strip() for p in parts if p.strip()]


def _lookup_head(part: str) -> list[str]:
    """Words of one command with leading assignments and keywords removed."""
    body = hookkit.words(part)
    while body and (_ASSIGNMENT.match(body[0]) or body[0] in _LEADING_KEYWORDS):
        body = body[1:]
    return body


def bash_lookups(command: str) -> int:
    """How many distinct lookups one Bash command line bundles. Heredoc
    bodies the shell does not run, set-up and test commands (cd, echo,
    ``[``, ``test`` ...), shell keywords and repeats of the same command
    are not counted."""
    seen: set[tuple[str, ...]] = set()
    for part in _sequential_commands(hookkit.strip_heredocs(command)):
        body = _lookup_head(part)
        if body and body[0] not in _NOT_LOOKUP:
            seen.add(tuple(body))
    return len(seen)


def is_bundled(name: str, tool_input: dict[str, Any]) -> bool:
    """A single Bash call that already bundles two or more lookups -- what
    the instructions ask for (one Bash running every query at once), so it
    counts like a batched response, not as one more single lookup."""
    return name == "Bash" and bash_lookups(str(tool_input.get("command", ""))) >= 2


def is_single_read(response: hookkit.Response) -> bool:
    """One read-only call that is not itself a bundle of lookups."""
    if len(response.uses) != 1:
        return False
    use = response.uses[0]
    return is_read(use.name, use.tool_input) and not is_bundled(use.name, use.tool_input)


def single_read_run(responses: list[hookkit.Response]) -> int:
    """How many responses at the end each made exactly one read-only call
    that does not bundle several lookups (is_single_read)."""
    run = 0
    for response in reversed(responses):
        if is_single_read(response):
            run += 1
        else:
            break
    return run


def main(argv: list[str]) -> int:
    try:
        data = json.load(sys.stdin)
        raw_path = data.get("transcript_path")
        if not raw_path or not os.path.exists(raw_path):
            return 0
        run = single_read_run(hookkit.responses_since_prompt(hookkit.read_records(raw_path)))
    except Exception:  # noqa: BLE001 - never fail the tool call
        return 0
    if run == 0 or run % NUDGE_EVERY:
        return 0
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": build_message(run, delegation_enabled()),
        },
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
