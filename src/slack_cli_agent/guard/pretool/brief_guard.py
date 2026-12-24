"""PreToolUse guard: an investigating worker gets a brief with concrete targets and a stop condition.

A thin brief makes probe, analyst and lookup workers read wide. A brief that
names no file target (a path with an extension, ``path:line``, a URL, a read
command, or a quoted search term) or no stop condition (stop on first hit, a call limit) is denied
once per request with a fixed reason; the second attempt goes through, so the
guard cannot loop. The plan's branch sources, when present, are listed as
candidate targets. Other workers (handoff, coder, ...) and the planner are never touched.

Runs inside guard/pretool/dispatch; ``<python> <this file>`` runs it alone.
Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import re
import sys
import time
from collections.abc import Mapping
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit, plan_agent
    from slack_cli_agent.guard.delegation import AGENT_TOOLS
    from slack_cli_agent.guard.hookkit import request_records
    from slack_cli_agent.guard.pretool import agent_schema_guard, plan_gate
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, plan_agent
    from slack_cli_agent.guard.delegation import AGENT_TOOLS
    from slack_cli_agent.guard.hookkit import request_records
    from slack_cli_agent.guard.pretool import agent_schema_guard, plan_gate

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "brief_guard"

#: Start of every denial reason; a denied call's tool_result carries it.
MARKER = "[지시문 대상]"

#: Workers that search wide when the brief does not bound them.
INVESTIGATORS = frozenset({"probe", "analyst", "lookup"})

#: A path or file name ending in an extension, optionally with ``:line`` or ``:from-to``.
_FILE = re.compile(r"[\w.~/-]*[\w-]\.[A-Za-z][A-Za-z0-9]{0,5}(?::\d+(?:-\d+)?)?(?![\w/])")
#: A search term in backticks or quotes.
_TERM = re.compile(r"`[^`\n]{2,}`|\"[^\"\n]{2,}\"|'[^'\n]{2,}'")
#: A web address; one ending in a slash or a query string is not caught by ``_FILE``.
_URL = re.compile(r"https?://[\w-]+\.[\w-]+")
_VERSION = re.compile(r"\d+\.\d+")
_PLAN_HINTS = 3

REASON = (
    MARKER + " 조사 작업자(probe, analyst, lookup)의 지시문에 조회 대상이나 종료 조건이 없다. "
    "범위에 읽을 파일 경로(가능하면 :줄 범위)나 grep 할 검색어를 적고, "
    "종료 조건(찾으면 멈춘다, 조회 N회 이내)을 적어 같은 호출을 다시 낸다. 디렉터리 전체 탐색은 적지 않는다."
)


def has_target(prompt: str) -> bool:
    """True when the prompt has a ``target:`` line, names a file target, a URL, a read command or a search term."""
    if agent_schema_guard.labelled(prompt, "target") or _URL.search(prompt):
        return True
    if agent_schema_guard.has_read_command(prompt):
        return True
    for match in _FILE.finditer(prompt):
        if not _VERSION.fullmatch(match.group(0)):
            return True
    return bool(_TERM.search(prompt))


def has_stop(prompt: str) -> bool:
    return agent_schema_guard.labelled(prompt, "stop_condition") or agent_schema_guard.has_stop_words(prompt)


def missing_parts(prompt: str) -> list[str]:
    parts = []
    if not has_target(prompt):
        parts.append("조회 대상")
    if not has_stop(prompt):
        parts.append("종료 조건")
    return parts


def plan_sources(transcript: str, now: float) -> list[str]:
    """Branch sources of the request's plan, as candidate targets."""
    plan = plan_gate._read_plan(plan_gate.plan_path(transcript), now)
    if plan is None or plan.get("status") != "ok":
        return []
    sources = [str(b.get("source") or "").strip() for b in plan.get("branches") or [] if isinstance(b, Mapping)]
    return [s for s in dict.fromkeys(sources) if s][:_PLAN_HINTS]


def denied_before(call: hookkit.Call) -> bool:
    """True when this request already had a call of this guard denied."""
    responses = hookkit.responses_since_prompt(request_records(call.records()), MARKER)
    return any(use.denied for response in responses for use in response.uses)


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name not in AGENT_TOOLS or call.data.get("agent_id"):
        return None
    tool_input = call.tool_input
    if plan_agent.is_planner_call(call.tool_name, tool_input):
        return None
    if str(tool_input.get("subagent_type") or "") not in INVESTIGATORS:
        return None
    prompt = str(tool_input.get("prompt") or "")
    if not missing_parts(prompt) or denied_before(call):
        return None
    reason = REASON
    sources = plan_sources(str(call.data.get("transcript_path") or ""), time.time())
    if sources:
        reason += " 계획의 원천: " + " / ".join(sources)
    return hookkit.GuardResult(deny=reason, rule_id="brief_target", match=",".join(missing_parts(prompt)))


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
