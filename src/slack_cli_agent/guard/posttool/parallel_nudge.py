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
    r"|\blaunchctl\s|open\([^)]*['\"][wa]b?['\"]|\.write_text\(|\.write\()"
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


def single_read_run(responses: list[hookkit.Response]) -> int:
    """How many responses at the end each made exactly one read-only call."""
    run = 0
    for response in reversed(responses):
        if len(response.uses) == 1 and is_read(response.uses[0].name, response.uses[0].tool_input):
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
