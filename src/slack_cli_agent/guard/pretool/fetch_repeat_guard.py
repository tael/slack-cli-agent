"""PreToolUse guard: deny a WebFetch that the same agent already tried.

A host that blocks automated clients makes WebFetch wait for its whole
timeout (60 s) and fail; agents then try other pages on the same host and
wait again. An agent also fetches a URL it already holds the result of.

Behaviour
- Read the calling agent's own transcript: the whole subagent record next to
  the session transcript when the hook input carries ``agent_id``, otherwise
  the session transcript after the last human input.
- Deny a WebFetch whose host already returned a timeout error there, and a
  WebFetch of a URL that already returned a result there.
- Everything else passes, including other tools and a host that failed for a
  reason other than a timeout.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "fetch_repeat_guard"

FETCH_TOOL = "WebFetch"
#: WebFetch's error texts when the page did not answer in time.
TIMEOUT_MARKS = ("timeout of", "No data for")

TIMEOUT_REASON = (
    "[응답 없는 사이트] {host} 는 이 작업에서 이미 WebFetch 타임아웃으로 실패했다. 같은 사이트의 다른 "
    "페이지도 자동 조회를 막아 다시 기다리게 된다. 다른 출처를 찾거나 실패 항목에 적고 넘어간다."
)
REPEAT_REASON = (
    "[이미 받은 페이지] {url} 는 이 작업에서 이미 받았다. 위 결과를 다시 쓴다. 다른 내용이 필요하면 "
    "그 결과에서 찾거나 다른 페이지를 연다."
)


DEFAULT_PORTS = {"http": 80, "https": 443}


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").rstrip(".").removeprefix("www.")


def normalize_url(url: str) -> str:
    """Scheme and host lowercased, trailing dot, default port and fragment dropped."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").rstrip(".")
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host if port in (None, DEFAULT_PORTS.get(scheme)) else f"{host}:{port}"
    return urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))


def agent_records(data: dict[str, Any]) -> list[dict[str, Any]]:
    path = data.get("transcript_path")
    if not path:
        return []
    session = Path(str(path))
    agent = data.get("agent_id")
    if agent:
        own = session.with_suffix("") / "subagents" / f"agent-{agent}.jsonl"
        return hookkit.read_records(own, tail_bytes=None) if own.exists() else []
    records = hookkit.read_records(session)
    starts = [i for i, row in enumerate(records) if hookkit.is_human_input(row)]
    return records[starts[-1] + 1:] if starts else records


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return ""


def past_fetches(records: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    """(hosts that timed out, URLs that returned a result) in ``records``."""
    urls: dict[str, str] = {}
    timed_out: set[str] = set()
    fetched: set[str] = set()
    for record in records:
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == FETCH_TOOL:
                url = (block.get("input") or {}).get("url")
                if isinstance(url, str):
                    urls[str(block.get("id"))] = normalize_url(url)
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in urls:
                url = urls[str(block.get("tool_use_id"))]
                if not block.get("is_error"):
                    fetched.add(url)
                elif any(mark in _content_text(block.get("content")) for mark in TIMEOUT_MARKS):
                    timed_out.add(_host(url))
    return timed_out, fetched


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name != FETCH_TOOL:
        return None
    url = call.tool_input.get("url")
    if not isinstance(url, str):
        return None
    records = agent_records(call.data)
    if not records:
        return None
    timed_out, fetched = past_fetches(records)
    host = _host(url)
    if host and host in timed_out:
        return hookkit.GuardResult(deny=TIMEOUT_REASON.format(host=host), rule_id="timed_out_host")
    if normalize_url(url) in fetched:
        return hookkit.GuardResult(deny=REPEAT_REASON.format(url=url), rule_id="repeat_url")
    return None


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
