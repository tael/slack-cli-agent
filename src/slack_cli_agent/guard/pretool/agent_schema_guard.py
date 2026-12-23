"""PreToolUse guard: an investigating worker call carries target, stop_condition and output_format.

Each field is a non-empty value in the tool input, or a ``field:`` labelled
line in the prompt (the Agent tool may not pass extra keys through). A read
command also names the target, and a sentence asking for a stated shape back
also gives the output format. A call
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


#: Korean brief-template labels accepted in place of each field's English label.
KOREAN_LABELS = {
    "target": ("범위", "조회 대상", "대상"),
    "stop_condition": ("조회", "종료"),
    "output_format": ("반환", "출력", "기대 출력"),
}
#: Stop on first hit, or a numeric limit on calls.
STOP_PATTERN = re.compile(
    r"멈춘|멈추|중단|그만|확인되면|찾으면|나오면|(?:최대|상한|이내)\s*\d+\s*(?:회|번)|\d+\s*(?:회|번)\s*(?:이내|까지|만)"
)

#: A read-only repository command; naming one says what to look up.
_READ_COMMAND = re.compile(
    r"(?<![\w-])(?:gh\s+(?:api\s+[\w/]|(?:pr|issue|run|release|workflow)\s+(?:list|view|diff|checks|status)\b)"
    r"|git\s+(?:log|show|diff|status|blame|grep|merge-base|rev-list|ls-files|ls-remote)\b)"
)
#: A prohibition segment; a command named there is not a lookup.
_FORBIDDEN = re.compile(r"금지[^\n/]*")
#: A sentence that asks for a stated shape back, such as one line per item or a list.
_RETURN_SENTENCE = re.compile(
    r"(?:한 줄|줄씩|줄로|표로|JSON|블록|원문|목록|건수|개수|여부|번호)"
    r"(?:(?![.?!]\s)[^\n])*?"
    r"(?:돌려\s?(?:줘|주세요|주십시오|달라)|반환(?:해\s?줘|해라|하라|하세요|한다)"
    r"|(?:보고|답)해(?:\s?줘|라)?(?=[.\s]|$)|알려\s?(?:줘|주세요))"
)

#: Section number some briefs put before a label.
_CIRCLED = "[①-⑨]"
#: Optional word and optional parenthetical note between a label and its colon.
_LABEL_SUFFIX = r"(?:\s*(?:형식|조건|기한))?(?:\s*[(（][^)）\n]*[)）])?"


def _label_line(prompt: str, label: str) -> bool:
    """True when ``label`` has a real value (not a ``<...>`` placeholder).

    The label starts a line, a sentence or a ``" / "`` segment and takes a colon,
    or it is a circled-number heading followed by a list item.
    """
    name = label + _LABEL_SUFFIX
    inline = rf"(?:^|\s/\s|\.[ \t])\s*(?:{_CIRCLED}|[-*])?\s*{name}\s*[:=：]\s*(?!<)\S"
    heading = rf"^[ \t]*{_CIRCLED}[ \t]*{name}[ \t]*\n(?:[ \t]*\n)?[ \t]*[-*][ \t]+(?!<)\S"
    return bool(re.search(rf"(?im){inline}|{heading}", prompt))


def has_stop_words(prompt: str) -> bool:
    """True when the prompt states a stop rule outside ``<...>`` placeholders."""
    return bool(STOP_PATTERN.search(re.sub(r"<[^>\n]*>", "", prompt)))


def has_read_command(prompt: str) -> bool:
    """True when the prompt names a read-only command outside a prohibition."""
    return bool(_READ_COMMAND.search(_FORBIDDEN.sub("", prompt)))


def labelled(prompt: str, field: str) -> bool:
    """True when the prompt has an English ``field:`` label with a real value."""
    return _label_line(prompt, field)


def satisfied(prompt: str, field: str) -> bool:
    """True when the prompt supplies ``field`` by a label or by plain wording that states it."""
    if any(_label_line(prompt, label) for label in (field, *KOREAN_LABELS.get(field, ()))):
        return True
    if field == "target":
        return has_read_command(prompt)
    if field == "output_format":
        return bool(_RETURN_SENTENCE.search(re.sub(r"<[^>\n]*>", "", prompt)))
    return has_stop_words(prompt)


def missing_fields(tool_input: dict[str, object]) -> list[str]:
    prompt = str(tool_input.get("prompt") or "")
    return [f for f in REQUIRED_FIELDS if not str(tool_input.get(f) or "").strip() and not satisfied(prompt, f)]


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
