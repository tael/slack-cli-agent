"""PreToolUse guard: an investigating worker call carries target, stop_condition and output_format.

Each field is a non-empty value in the tool input, or a ``field:`` labelled
line in the prompt (the Agent tool may not pass extra keys through). A call
missing any field is denied on the first attempt with a structured JSON error
that lists the missing fields. The planner, other workers and subagent calls
are never touched.

Runs inside guard/pretool/dispatch; ``<python> <this file>`` runs it alone.
Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit, plan_agent
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, plan_agent

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "agent_schema_guard"

#: Start of every denial reason.
MARKER = "[Agent 스키마]"

AGENT_TOOLS = frozenset({"Agent", "Task"})
INVESTIGATORS = frozenset({"probe", "analyst", "lookup"})
REQUIRED_FIELDS = ("target", "stop_condition", "output_format")
#: One-line example shared with flow_delegation_note.md; a unit test keeps both in sync.
LABEL_EXAMPLE = ", ".join(f"{f}:" for f in REQUIRED_FIELDS)
#: Fill-in line per field, shown for the fields a call lacks.
TEMPLATE_LINES = {
    "target": "target: <읽을 파일 경로(:줄 범위) 또는 grep 할 `검색어`>",
    "stop_condition": "stop_condition: <찾으면 멈춘다. 조회 N회 이내>",
    "output_format": "output_format: <결론 한 줄, 근거 위치>",
}


def labelled(prompt: str, field: str) -> bool:
    """True when the prompt has a ``field:`` line with a real value (not an unfilled ``<...>`` placeholder)."""
    return bool(re.search(rf"(?im)^\s*[-*]?\s*{field}\s*[:=]\s*(?!<)\S", prompt))


def missing_fields(tool_input: dict[str, object]) -> list[str]:
    prompt = str(tool_input.get("prompt") or "")
    return [f for f in REQUIRED_FIELDS if not str(tool_input.get(f) or "").strip() and not labelled(prompt, f)]


def reason(missing: list[str]) -> str:
    payload = {
        "error": "missing_required_fields",
        "tool": "Agent",
        "missing": missing,
        "required": list(REQUIRED_FIELDS),
        "template": [TEMPLATE_LINES[f] for f in missing],
    }
    return (
        MARKER + " Agent 호출에 필수 필드가 없다. target(읽을 파일·검색어), stop_condition(멈추는 조건), "
        "output_format(반환 형식)을 입력에 채워 같은 호출을 다시 낸다. "
        f"지시문에 {LABEL_EXAMPLE} 줄을 적어도 된다. 빠진 항목의 양식 :\n"
        + "\n".join(TEMPLATE_LINES[f] for f in missing)
        + "\n"
        + json.dumps(payload, ensure_ascii=False)
    )


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name not in AGENT_TOOLS or call.data.get("agent_id"):
        return None
    tool_input = call.tool_input
    if plan_agent.is_planner_call(call.tool_name, tool_input):
        return None
    if str(tool_input.get("subagent_type") or "") not in INVESTIGATORS:
        return None
    missing = missing_fields(tool_input)
    if not missing:
        return None
    return hookkit.GuardResult(deny=reason(missing), rule_id="agent_schema", match=",".join(missing))


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
