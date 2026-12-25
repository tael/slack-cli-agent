"""Circuit breaker state for tools and hosts that answer 429 or time out.

The PreToolUse guard (pretool/circuit_guard) asks :meth:`Breaker.admit`; the
PostToolUse and PostToolUseFailure hook (posttool/circuit_record) reports how
the call ended. The state file is shared by every turn of one bot, so a host
that told one turn to wait is not tried again by the next.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import fetch_repeat_guard as fetches
from slack_cli_agent.storage.atomic_file import file_lock, write_text_atomic
from slack_cli_agent.storage.json_file import read_json_mapping

STATE_FILE = "tool-circuit.json"
#: Failures in a row that open the circuit when the reply names no wait.
THRESHOLD = 2
#: Failures further apart than this are not "in a row".
STALE_SEC = 600.0
DEFAULT_COOLDOWN_SEC = 60.0
#: A longer Retry-After is cut here; the next probe learns whether it still holds.
MAX_COOLDOWN_SEC = 600.0
#: How long one half-open probe keeps others out if it never reports back.
PROBE_SEC = 120.0

LIMITED = "limited"
TIMEOUT = "timeout"

_LIMITED = re.compile(
    r"too many requests|(?:status(?:[ _]code)?|HTTP(?:/[\d.]+)?|error)[ :=]{1,3}429\b|rate[ _-]?limit(?:ed| exceeded)",
    re.IGNORECASE,
)
_TIMEOUT = re.compile(r"timed out|timeout of \d+ ?ms|ETIMEDOUT|deadline exceeded|request timeout", re.IGNORECASE)
_RETRY_SECONDS = re.compile(r"retry[ _-]?after[\"']?\s*[:=]?\s*[\"']?(\d+)", re.IGNORECASE)
_RETRY_DATE = re.compile(r"retry-after:\s*([A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4} [\d:]{8} GMT)", re.IGNORECASE)
_CURL_TIMEOUT_EXIT = 28
#: A shell fetch prints whatever the page says, so only the client's own words count.
_SHELL_LIMITED = re.compile(r"^HTTP/[\d.]+ 429\b|returned error: 429\b|\bERROR 429\b", re.MULTILINE)
#: A successful call proves less: only a response header line, not text quoting an error.
_STATUS_LINE_429 = re.compile(r"^HTTP/[\d.]+ 429\b", re.MULTILINE)
_SHELL_TIMEOUT = re.compile(r"curl: \(28\)|Command timed out after")

REASON = (
    "[도구 쿨다운] {target} 는 {cause} 실패가 이어져 {seconds}초 동안 부르지 않는다. "
    "기다리거나 다시 부르지 말고 {hint}."
)
PROBE_REASON = (
    "[도구 쿨다운] {target} 는 {cause} 뒤 시험 호출 1건의 결과를 기다리는 중이다(최대 {seconds}초). "
    "다시 부르지 말고 {hint}."
)
CAUSES = {LIMITED: "429(요청 과다)", TIMEOUT: "시간 초과"}
HOST_HINT = "다른 출처나 검색 도구를 쓰고, 없으면 확인하지 못했다고 답에 적는다"
TOOL_HINT = "같은 일을 하는 다른 도구를 쓰고, 없으면 확인하지 못했다고 답에 적는다"


@dataclass(frozen=True)
class Failure:
    kind: str
    retry_after: float | None = None


def target(tool_name: str, tool_input: Mapping[str, Any]) -> str | None:
    """What a failure of this call is counted against: the one host a web call
    names, or the tool itself for a search or MCP tool. None is not tracked."""
    if tool_name == "WebSearch" or tool_name.startswith("mcp__"):
        return tool_name
    if tool_name == fetches.FETCH_TOOL:
        text = str(tool_input.get("url") or "")
    elif tool_name == fetches.BASH_TOOL:
        text = str(tool_input.get("command") or "")
        if not (fetches.CURL_WORDS.search(text) or fetches.WGET_WORDS.search(text)):
            return None
    else:
        return None
    hosts = fetches.hosts_in(text, with_original=False)
    return next(iter(hosts)) if len(hosts) == 1 else None


def retry_after(text: str, now: float) -> float | None:
    seconds = _RETRY_SECONDS.search(text)
    if seconds:
        return float(seconds.group(1))
    date = _RETRY_DATE.search(text)
    if not date:
        return None
    try:
        return max(0.0, parsedate_to_datetime(date.group(1)).timestamp() - now)
    except ValueError:
        return None


def classify(tool_name: str, error: str, now: float) -> Failure | None:
    """The 429 or timeout an error text reports, None for any other failure."""
    shell = tool_name == fetches.BASH_TOOL
    if (_SHELL_LIMITED if shell else _LIMITED).search(error):
        return Failure(LIMITED, retry_after(error, now))
    exit_code = fetches.EXIT_CODE.match(error)
    curl_timeout = shell and exit_code is not None and int(exit_code.group(1)) == _CURL_TIMEOUT_EXIT
    if curl_timeout or (_SHELL_TIMEOUT if shell else _TIMEOUT).search(error):
        return Failure(TIMEOUT)
    return None


def classify_output(tool_name: str, response: Any, now: float) -> Failure | None:
    """A shell fetch that exits 0 while printing a 429 status line."""
    if tool_name != fetches.BASH_TOOL or not isinstance(response, Mapping):
        return None
    stdout = str(response.get("stdout") or "")
    if not _STATUS_LINE_429.search(stdout):
        return None
    return Failure(LIMITED, retry_after(stdout, now))


class Breaker:
    """closed -> open (cooldown) -> half-open (one probe) -> closed or open."""

    def __init__(self, state_dir: Path, clock: Callable[[], float]) -> None:
        self._path = state_dir / STATE_FILE
        self._clock = clock

    def admit(self, key: str) -> str | None:
        """The refusal for a call to ``key``, None when it may run. The first
        call after a cooldown becomes the probe."""
        if key not in read_json_mapping(self._path):
            return None
        with file_lock(self._path):
            state = read_json_mapping(self._path)
            entry = state.get(key)
            if not isinstance(entry, dict) or not entry.get("open_until"):
                return None
            now = self._clock()
            hint = TOOL_HINT if key == "WebSearch" or key.startswith("mcp__") else HOST_HINT
            cause = CAUSES.get(str(entry.get("cause")), str(entry.get("cause")))
            for until, reason in ((entry["open_until"], REASON), (entry.get("probe_until", 0), PROBE_REASON)):
                if until > now:
                    return reason.format(target=key, cause=cause, seconds=math.ceil(until - now), hint=hint)
            entry["probe_until"] = now + PROBE_SEC
            self._write(state)
        return None

    def failure(self, key: str, failure: Failure) -> None:
        with file_lock(self._path):
            state = read_json_mapping(self._path)
            now = self._clock()
            old = state.get(key)
            entry = old if isinstance(old, dict) else {}
            was_open = bool(entry.get("open_until"))
            if not was_open and now - entry.get("last_failure", now) > STALE_SEC:
                entry = {}
            entry.update(failures=entry.get("failures", 0) + 1, last_failure=now, cause=failure.kind)
            entry.pop("probe_until", None)
            if was_open or failure.retry_after is not None or entry["failures"] >= THRESHOLD:
                wait = DEFAULT_COOLDOWN_SEC if failure.retry_after is None else failure.retry_after
                entry["open_until"] = max(entry.get("open_until", 0), now + min(wait, MAX_COOLDOWN_SEC))
            state[key] = entry
            self._write(state)

    def success(self, key: str) -> None:
        if key not in read_json_mapping(self._path):
            return
        with file_lock(self._path):
            state = read_json_mapping(self._path)
            if state.pop(key, None) is not None:
                self._write(state)

    def _write(self, state: Mapping[str, Any]) -> None:
        write_text_atomic(self._path, json.dumps(state, ensure_ascii=False) + "\n")


def breaker(env: Mapping[str, str], clock: Callable[[], float]) -> Breaker | None:
    state_dir = env.get(hookkit.STATE_DIR_ENV)
    return Breaker(Path(state_dir), clock) if state_dir else None
