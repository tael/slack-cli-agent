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
  whose target URL (not a referer, header, data or proxy value) is on a host
  that returned a WebFetch timeout error anywhere in the request.
- Deny a WebFetch of a URL that already returned a result in the calling
  agent's own transcript (the subagent record for ``agent_id``, otherwise the
  main session's request part).
- Everything else passes, including a host that failed for a reason other
  than a timeout.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import json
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
NETWORK_HEADS = frozenset({"curl", "wget"})
BROWSER_SCRIPT = "browser.mjs"
URL_WORD = re.compile(r"^https?://\S+$")
#: Options whose value is a URL the command sends, not the one it fetches.
NON_TARGET_OPTIONS = frozenset({
    "-e", "--referer", "-H", "--header", "-d", "--data", "--data-raw", "--data-binary",
    "--data-urlencode", "-F", "--form", "-x", "--proxy",
})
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
    if not starts:
        records = hookkit.read_records(session, tail_bytes=None)
        starts = [i for i, row in enumerate(records) if hookkit.is_human_input(row)]
    return records[starts[-1]:] if starts else records


def _fetch_lines(path: Path) -> list[dict[str, Any]]:
    """Only the records that can name a WebFetch call or its timeout; a
    request can hold many large subagent records."""
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    keys = [FETCH_TOOL.encode(), *(mark.encode() for mark in TIMEOUT_MARKS)]
    records: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not any(key in line for key in keys):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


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
    session written since the request started. Without a start time only
    the calling agent's own records count."""
    path = data.get("transcript_path")
    if not path:
        return []
    session = Path(str(path))
    main = _main_request(session)
    start = next((t for t in map(_timestamp, main) if t is not None), None)
    if start is None:
        return main + (agent_records(data) if data.get("agent_id") else [])
    records = list(main)
    for sub in sorted((session.with_suffix("") / "subagents").glob("agent-*.jsonl")):
        try:
            if sub.stat().st_mtime < start:
                continue
        except OSError:
            continue
        for record in _fetch_lines(sub):
            stamp = _timestamp(record)
            if stamp is None or stamp >= start:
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


WRAPPERS = frozenset({"command", "env", "nice", "sudo", "exec", "time"})
TIMEOUTS = frozenset({"timeout", "gtimeout"})


def _strip_wrappers(words: list[str]) -> list[str]:
    """``words`` without leading assignments, ``timeout 40`` and wrappers."""
    i = 0
    while i < len(words):
        word = words[i]
        if ("=" in word.split("/", 1)[0] and not word.startswith("-")) or word in WRAPPERS:
            i += 1
        elif word in TIMEOUTS:
            i += 1
            while i < len(words) and (words[i].startswith("-") or words[i][:1].isdigit()):
                i += 1
        else:
            break
    return words[i:]


def _command_targets(command: str, cwd: str | None) -> list[str]:
    """URLs a ``curl``/``wget``/``browser.mjs`` command in ``command`` fetches."""
    segments = hookkit.command_segments(command, cwd)
    for inner in hookkit.inner_shell_cmds(command):
        segments.extend(hookkit.command_segments(inner, cwd))
    urls: list[str] = []
    for segment in segments:
        words = _strip_wrappers(list(segment.words))
        if not words:
            continue
        head = Path(words[0]).name
        if head not in NETWORK_HEADS and not any(Path(w).name == BROWSER_SCRIPT for w in words[:2]):
            continue
        skip = False
        for word in words[1:]:
            if skip:
                skip = False
                continue
            if word in NON_TARGET_OPTIONS:
                skip = True
                continue
            if URL_WORD.match(word):
                urls.append(word)
    return urls


def _hosts_called(call: hookkit.Call) -> tuple[list[str], str | None]:
    """Hosts the call reaches and, for a WebFetch, its URL."""
    if call.tool_name == FETCH_TOOL:
        url = call.tool_input.get("url")
        return ([_host(url)], url) if isinstance(url, str) else ([], None)
    if call.tool_name == "Bash":
        cwd = call.data.get("cwd")
        command = str(call.tool_input.get("command", ""))
        return [_host(u) for u in _command_targets(command, cwd if isinstance(cwd, str) else None)], None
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
