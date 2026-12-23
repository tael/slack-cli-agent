"""PostToolUse hook: break a run of one-at-a-time lookups inside a turn.

The rule "batch
independent lookups into one response" sits in the instructions already, but
as one line among hundreds the model does not recall it mid-investigation, so
the reminder is repeated at the moment it applies.

Behaviour
- After every tool call, read the tail of the transcript and group this
  request's assistant responses (one message id = one response).
- When NUDGE_EVERY responses in a row each made a single read-only call or a
  single subagent branch (not the planning step), add
  an ``additionalContext`` reminder. It repeats every NUDGE_EVERY more.
- After a subagent result the reminder says to answer once the report covers
  what was asked, instead of asking for more lookups.
- A response that already called two or more tools resets the run, so the
  reminder never lands right after a batched response.
- Never blocks: some lookups really do need the previous result to decide the
  next one.
- One parallel-nudge.jsonl line per reminder, written on the next hook run so
  the line can carry how many tool_use blocks the response after it held.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()

NUDGE_EVERY = 1

#: One line per reminder, under SCA_STATE_DIR like the other hook logs.
NUDGE_LOG_FILE = "parallel-nudge.jsonl"
#: The reminder is logged one hook run later, when the response after it is
#: on the transcript and its tool_use blocks can be counted.
NUDGE_PENDING_FILE = "parallel-nudge-pending.json"
#: Thread coordinates the pipeline puts in the request header.
CHANNEL_RE = re.compile(r"channel=([A-Z0-9]+)")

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

MESSAGE = (
    "First privately list what you need next; then request every item that "
    "doesn't depend on another's result in this one response."
)
#: After a subagent report the next choice is answer or delegate again, so the
#: batching reminder would only invite more lookups.
AGENT_MESSAGE = (
    "보고가 질문한 항목을 모두 채우면 지금 답한다. "
    "질문이 묻지 않은 미확인 항목은 다시 맡기지 않는다. "
    "질문한 항목에 후속 조회가 필요하면 해도 된다."
)


def delegation_enabled(env: Any = None) -> bool:
    """AGENT_DELEGATION on: set and not "0". Absent or empty means off."""
    raw = (env if env is not None else os.environ).get(AGENT_DELEGATION_ENV, "")
    return str(raw).strip() not in ("", "0")


def build_message(run: int = 0, delegation: bool = False, tool_name: str = "") -> str:
    """The reminder. It does not vary with run length or tool set: naming a
    branch count or Agent in the batching wording steered the model into
    delegating instead of batching. Only a subagent result gets its own text."""
    return AGENT_MESSAGE if tool_name in AGENT_TOOLS else MESSAGE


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


#: Tool names that start a subagent, and the one subagent whose call is the
#: planning step the pipeline requires first rather than a branch of the work.
AGENT_TOOLS = frozenset({"Agent", "Task"})
PLANNER_TYPE = "planner"


def is_lone_branch(name: str, tool_input: dict[str, Any]) -> bool:
    """A subagent call that is not the planning step. One of these alone in a
    response is a branch sent without its independent siblings, the same
    pattern as a lone lookup, so it counts toward the run."""
    return name in AGENT_TOOLS and tool_input.get("subagent_type") != PLANNER_TYPE


def is_single_read(response: hookkit.Response) -> bool:
    """One read-only call, or one subagent branch, that is not itself a bundle
    of lookups."""
    if len(response.uses) != 1:
        return False
    use = response.uses[0]
    if is_lone_branch(use.name, use.tool_input):
        return True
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


def _state_dir(env: Any = None) -> Path | None:
    raw = (env if env is not None else os.environ).get(hookkit.STATE_DIR_ENV)
    return Path(raw) if raw else None


def channel_of(records: list[Any]) -> str | None:
    """Slack channel id from the thread coordinates in the request header."""
    for record in records:
        if not isinstance(record, dict) or record.get("type") != "user":
            continue
        message = record.get("message")
        content = message.get("content", "") if isinstance(message, dict) else ""
        found = CHANNEL_RE.search(json.dumps(content, ensure_ascii=False))
        if found:
            return found.group(1)
    return None


def uses_after(responses: list[hookkit.Response], message_id: Any) -> int | None:
    """tool_use blocks of the response after `message_id`. None while that
    response has not called a tool yet, or once the request has moved on."""
    for index, response in enumerate(responses):
        if response.message_id == message_id:
            following = responses[index + 1:]
            return len(following[0].uses) if following else None
    return None


def flush_pending(state_dir: Path | None, responses: list[hookkit.Response]) -> None:
    """Write the line held back from the previous reminder, now that the
    response after it can be counted. ``next_uses`` null means the request
    ended without another tool call."""
    if state_dir is None:
        return
    pending_path = state_dir / NUDGE_PENDING_FILE
    try:
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(pending, dict):
        pending_path.unlink(missing_ok=True)
        return
    message_id = pending.pop("message_id", None)
    next_uses = uses_after(responses, message_id)
    if next_uses is None and any(r.message_id == message_id for r in responses):
        return  # the response after the reminder is still open
    hookkit.append_jsonl(state_dir / NUDGE_LOG_FILE, {**pending, "next_uses": next_uses})
    pending_path.unlink(missing_ok=True)


def remember_pending(state_dir: Path | None, record: dict[str, Any]) -> None:
    if state_dir is None:
        return
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / NUDGE_PENDING_FILE).write_text(
            json.dumps(record, ensure_ascii=False), encoding="utf-8",
        )
    except OSError:
        return


def main(argv: list[str]) -> int:
    try:
        data = json.load(sys.stdin)
        raw_path = data.get("transcript_path")
        if not raw_path or not os.path.exists(raw_path):
            return 0
        records = hookkit.read_records(raw_path)
        responses = hookkit.responses_since_prompt(records)
        run = single_read_run(responses)
        state_dir = _state_dir()
        flush_pending(state_dir, responses)
    except Exception:  # noqa: BLE001 - never fail the tool call
        return 0
    if run == 0 or run % NUDGE_EVERY:
        return 0
    # Recording must not fail the tool call.
    with contextlib.suppress(Exception):
        trigger = responses[-1].uses[0]
        remember_pending(state_dir, {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "session": data.get("session_id"),
            "channel": channel_of(records),
            "run": run,
            "trigger_tool": trigger.name,
            "trigger_input": hookkit.summarize_input(trigger.tool_input),
            "message_id": responses[-1].message_id,
        })
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": build_message(run, delegation_enabled(), responses[-1].uses[0].name),
        },
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
