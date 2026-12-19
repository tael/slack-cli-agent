"""PreToolUse guard: keep blocked-site URLs away from the WebFetch-only worker.

`web-fetch` holds WebFetch and nothing else. A site that refuses automated
fetches (HTTP 403) ends the worker's turn there: it cannot change the user
agent or fall back to curl. A worker with Bash -- `lookup`, `analyst` -- can.

Denied: an Agent call whose subagent_type is `web-fetch` and whose prompt
holds a URL on one of ``BLOCKED_HOSTS``. Everything else passes: other tools,
other subagent types, other hosts.

Never fails the tool call -- every path ends in exit 0. A denial is
communicated through the PreToolUse JSON on stdout.
"""

from __future__ import annotations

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
NAME = "fetch_blocked_domain_guard"

#: Start of the denial reason.
MARKER = "[조회 거부 도메인]"

#: Hosts that answer an automated WebFetch with 403 but serve curl.
BLOCKED_HOSTS = ("www.daangn.com", "daangn.com")

#: Workers that cannot change the user agent or fall back to curl. gemini
#: fetches through agy, which sends the same automated request.
FETCH_ONLY_AGENTS = frozenset({"web-fetch", "gemini"})

AGENT_TOOLS = frozenset({"Agent", "Task"})

REASON = (
    MARKER + " {host} 는 자동 조회를 거부하는 사이트다(HTTP 403). `{agent}` 는 WebFetch 만 있어 "
    "사용자 에이전트를 바꾸거나 curl 로 돌아갈 수 없고, 같은 URL 을 다시 보내도 같은 결과다. "
    "Bash 가 붙은 lookup 이나 analyst 에 맡기고 브라우저 사용자 에이전트를 붙인 curl 로 "
    "받으라고 지시문에 적어 다시 부른다."
)

_URL_HOST = re.compile(r"https?://(?:[^/\s@]*@)?([A-Za-z0-9.-]+)", re.IGNORECASE)


def blocked_host(prompt: str) -> str | None:
    """The first blocked host named by a URL in the prompt, or None."""
    for match in _URL_HOST.finditer(prompt):
        host = match.group(1).lower().rstrip(".")
        if host in BLOCKED_HOSTS:
            return host
    return None


def deny_reason(data: dict[str, Any]) -> str | None:
    if str(data.get("tool_name") or "") not in AGENT_TOOLS:
        return None
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    agent = tool_input.get("subagent_type")
    prompt = tool_input.get("prompt")
    if agent not in FETCH_ONLY_AGENTS or not isinstance(prompt, str):
        return None
    host = blocked_host(prompt)
    return REASON.format(host=host, agent=agent) if host else None


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    reason = deny_reason(call.data)
    if reason is None:
        return None
    return hookkit.GuardResult(deny=reason, rule_id="blocked_host")


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
