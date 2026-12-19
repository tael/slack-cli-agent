"""PreToolUse guard: deny a WebFetch that the same agent already tried.

A host that blocks automated clients makes WebFetch wait for its whole
timeout (60 s) and fail; agents then try other pages on the same host and
wait again. An agent also fetches a URL it already holds the result of.

Behaviour
- Read the calling agent's own transcript: the whole subagent record next to
  the session transcript when the hook input carries ``agent_id``, otherwise
  the session transcript after the last human input.
- A host counts as unreachable after a WebFetch timeout or "unable to fetch"
  error, a curl/wget that exited with a connect or timeout code, or a
  browser.mjs open/goto that hit a navigation timeout.
- Deny a WebFetch, curl, wget or browser.mjs open/goto of an unreachable host
  (a web.archive.org URL counts as its original host), and a WebFetch of a URL
  that already returned a result there.
- Everything else passes, including other tools and a host that answered with
  an error status.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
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
#: WebFetch's error texts when the page did not answer in time or could not be fetched.
TIMEOUT_MARKS = ("timeout of", "No data for", "unable to fetch from")
#: curl exit codes: resolve, connect, timeout, TLS handshake, recv failure, partial transfer.
CURL_UNREACHABLE_EXITS = frozenset({6, 7, 28, 35, 52, 56})
WGET_UNREACHABLE_EXITS = frozenset({4})
BASH_TOOL = "Bash"
CURL_WORDS = re.compile(r"(?:^|[\s;&|(`])curl\s")
WGET_WORDS = re.compile(r"(?:^|[\s;&|(`])wget\s")
BROWSER_OPEN = re.compile(r"browser\.mjs\s+(?:open|goto)\b")
EXIT_CODE = re.compile(r"^Exit code (\d+)")
NAV_TIMEOUT = re.compile(r"Timeout \d+ms exceeded")
URL_IN_TEXT = re.compile(r"https?://[^\s\"'<>|;)\\]+")
HOST_NAME = re.compile(r"[a-z0-9][a-z0-9.-]*")
ARCHIVE_HOSTS = ("web.archive.org", "archive.org", "archive.ph", "archive.today")

TIMEOUT_REASON = (
    "[응답 없는 사이트] {host} 는 이 턴에서 이미 접근에 실패했다. 다른 도구로도 같은 결과이니 "
    "접근 불가라고 답에 적고 진행한다."
)
REPEAT_REASON = (
    "[이미 받은 페이지] {url} 는 이 작업에서 이미 받았다. 위 결과를 다시 쓴다. 다른 내용이 필요하면 "
    "그 결과에서 찾거나 다른 페이지를 연다."
)


DEFAULT_PORTS = {"http": 80, "https": 443}


def _host(url: str) -> str:
    try:
        hostname = urlsplit(url).hostname
    except ValueError:
        return ""
    return (hostname or "").rstrip(".").removeprefix("www.")


def normalize_url(url: str) -> str:
    """Scheme and host lowercased, trailing dot and default port dropped.

    Query and fragment are kept: offset/page style queries select other content.
    """
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").rstrip(".")
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host if port in (None, DEFAULT_PORTS.get(scheme)) else f"{host}:{port}"
    return urlunsplit((scheme, netloc, parts.path or "/", parts.query, parts.fragment))


def fetch_key(url: str, prompt: object) -> str:
    """Repeat key: the normalized URL plus a hash of the prompt (a different question is a new fetch)."""
    digest = hashlib.sha1(str(prompt or "").strip().encode("utf-8")).hexdigest()[:12]
    return f"{normalize_url(url)}\n{digest}"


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


def _is_local(host: str) -> bool:
    if host == "localhost" or host.endswith((".local", ".localhost")):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private


def hosts_in(text: str, with_original: bool = True) -> set[str]:
    """Hosts of the URLs in ``text``; a web archive URL adds its original host."""
    hosts: set[str] = set()
    for url in URL_IN_TEXT.findall(text):
        host = _host(url)
        if host:
            hosts.add(host)
        if with_original and host in ARCHIVE_HOSTS:
            hosts.update(_host(inner) for inner in URL_IN_TEXT.findall(url[4:]))
    return {host for host in hosts if HOST_NAME.fullmatch(host) and not _is_local(host)}


def _bash_failed_hosts(command: str, text: str) -> set[str]:
    failed = _bash_failed_hosts_any(command, text)
    return failed if len(hosts_in(command, with_original=False)) == 1 else set()


def _bash_failed_hosts_any(command: str, text: str) -> set[str]:
    exit_match = EXIT_CODE.match(text)
    code = int(exit_match.group(1)) if exit_match else None
    if code in CURL_UNREACHABLE_EXITS and CURL_WORDS.search(command):
        return hosts_in(command, with_original=False)
    if code in WGET_UNREACHABLE_EXITS and WGET_WORDS.search(command):
        return hosts_in(command, with_original=False)
    if BROWSER_OPEN.search(command) and NAV_TIMEOUT.search(text):
        return hosts_in(command, with_original=False)
    return set()


def _guarded_hosts(call: hookkit.Call) -> set[str]:
    if call.tool_name == FETCH_TOOL:
        url = call.tool_input.get("url")
        return hosts_in(url) if isinstance(url, str) else set()
    command = call.tool_input.get("command")
    if call.tool_name != BASH_TOOL or not isinstance(command, str):
        return set()
    if CURL_WORDS.search(command) or WGET_WORDS.search(command) or BROWSER_OPEN.search(command):
        return hosts_in(command)
    return set()


def past_fetches(records: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    """(hosts that failed to answer, URLs that returned a result) in ``records``."""
    fetch_urls: dict[str, str] = {}
    commands: dict[str, str] = {}
    unreachable: set[str] = set()
    fetched: set[str] = set()
    for record in records:
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            use_id = str(block.get("id") if block.get("type") == "tool_use" else block.get("tool_use_id"))
            if block.get("type") == "tool_use":
                tool_input = block.get("input") or {}
                if block.get("name") == FETCH_TOOL and isinstance(tool_input.get("url"), str):
                    fetch_urls[use_id] = fetch_key(tool_input["url"], tool_input.get("prompt"))
                elif block.get("name") == BASH_TOOL and isinstance(tool_input.get("command"), str):
                    commands[use_id] = tool_input["command"]
            elif block.get("type") == "tool_result":
                text = _content_text(block.get("content"))
                if use_id in fetch_urls:
                    key = fetch_urls[use_id]
                    if not block.get("is_error"):
                        fetched.add(key)
                    elif any(mark in text for mark in TIMEOUT_MARKS):
                        unreachable.add(_host(key.split("\n", 1)[0]))
                elif use_id in commands and block.get("is_error"):
                    unreachable |= _bash_failed_hosts(commands[use_id], text)
    return unreachable, fetched


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    hosts = _guarded_hosts(call)
    if not hosts:
        return None
    records = agent_records(call.data)
    if not records:
        return None
    unreachable, fetched = past_fetches(records)
    for host in sorted(hosts & unreachable):
        return hookkit.GuardResult(deny=TIMEOUT_REASON.format(host=host), rule_id="timed_out_host")
    url = call.tool_input.get("url")
    if not (call.tool_name == FETCH_TOOL and isinstance(url, str)):
        return None
    if fetch_key(url, call.tool_input.get("prompt")) in fetched:
        return hookkit.GuardResult(deny=REPEAT_REASON.format(url=url), rule_id="repeat_url")
    return None


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
