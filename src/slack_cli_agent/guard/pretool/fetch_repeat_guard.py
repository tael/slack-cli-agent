"""PreToolUse guard: deny a fetch from a host that already timed out in this
request, and a WebFetch the same agent already made.

A host that blocks automated clients makes WebFetch wait for its whole
timeout (30-60 s) and fail; the main session then delegates the same host to
another worker, and workers retry it with WebFetch, curl or the browser and
wait again. An agent also fetches a URL it already holds the result of.

Behaviour
- The request is the main session transcript after its last human input plus
  every subagent record of that session written since then.
- Deny a WebFetch, and a Bash ``curl``/``wget``/``browser.mjs`` command
  naming a URL, whose host returned a WebFetch timeout error anywhere in the
  request.
- Deny a WebFetch of a URL that already returned a result in the calling
  agent's own transcript (the subagent record for ``agent_id``, otherwise the
  main session's request part).
- Everything else passes, including a host that failed for a reason other
  than a timeout.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import re
import sys
from datetime import datetime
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
NETWORK_COMMAND = re.compile(r"(?:^|[\s;&|(/])(?:curl|wget|browser\.mjs)(?=\s)")
URL_IN_COMMAND = re.compile(r"https?://[^\s'\"<>()]+")
#: WebFetch's error texts when the page did not answer in time.
TIMEOUT_MARKS = ("timeout of", "No data for")

TIMEOUT_REASON = (
    "[응답 없는 사이트] {host} 는 이 요청에서 이미 WebFetch 타임아웃으로 실패했다. 같은 사이트는 "
    "WebFetch·curl·브라우저 어느 경로로도 다시 기다리게 된다. 웹 아카이브 같은 다른 출처를 쓰거나 "
    "실패 항목에 적고 넘어간다."
)
REPEAT_REASON = (
    "[이미 받은 페이지] {url} 는 이 작업에서 이미 받았다. 위 결과를 다시 쓴다. 다른 내용이 필요하면 "
    "그 결과에서 찾거나 다른 페이지를 연다."
)


DEFAULT_PORTS = {"http": 80, "https": 443}


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").rstrip(".").removeprefix("www.")
    except ValueError:
        return ""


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


def _main_request(session: Path) -> list[dict[str, Any]]:
    records = hookkit.read_records(session)
    starts = [i for i, row in enumerate(records) if hookkit.is_human_input(row)]
    return records[starts[-1]:] if starts else records


def _timestamp(record: dict[str, Any]) -> float | None:
    value = record.get("timestamp")
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def agent_records(data: dict[str, Any]) -> list[dict[str, Any]]:
    path = data.get("transcript_path")
    if not path:
        return []
    session = Path(str(path))
    agent = data.get("agent_id")
    if agent:
        own = session.with_suffix("") / "subagents" / f"agent-{agent}.jsonl"
        return hookkit.read_records(own, tail_bytes=None) if own.exists() else []
    return _main_request(session)


def request_records(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The main session's request part and every subagent record of the
    session written since the request started."""
    path = data.get("transcript_path")
    if not path:
        return []
    session = Path(str(path))
    main = _main_request(session)
    start = next((t for t in map(_timestamp, main) if t is not None), None)
    records = list(main)
    for sub in sorted((session.with_suffix("") / "subagents").glob("agent-*.jsonl")):
        try:
            if start is not None and sub.stat().st_mtime < start:
                continue
        except OSError:
            continue
        for record in hookkit.read_records(sub, tail_bytes=None):
            stamp = _timestamp(record)
            if start is None or (stamp is not None and stamp >= start):
                records.append(record)
    return records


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


def _hosts_called(call: hookkit.Call) -> tuple[list[str], str | None]:
    """Hosts the call reaches and, for a WebFetch, its URL."""
    if call.tool_name == FETCH_TOOL:
        url = call.tool_input.get("url")
        return ([_host(url)], url) if isinstance(url, str) else ([], None)
    if call.tool_name == "Bash":
        command = str(call.tool_input.get("command", ""))
        if NETWORK_COMMAND.search(command):
            return [_host(url) for url in URL_IN_COMMAND.findall(command)], None
    return [], None


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    hosts, url = _hosts_called(call)
    hosts = [host for host in hosts if host]
    if not hosts:
        return None
    timed_out, _ = past_fetches(request_records(call.data))
    dead = next((host for host in hosts if host in timed_out), None)
    if dead:
        return hookkit.GuardResult(deny=TIMEOUT_REASON.format(host=dead), rule_id="timed_out_host")
    if url is not None:
        _, fetched = past_fetches(agent_records(call.data))
        if normalize_url(url) in fetched:
            return hookkit.GuardResult(deny=REPEAT_REASON.format(url=url), rule_id="repeat_url")
    return None


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
