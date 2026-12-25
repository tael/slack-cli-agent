"""Circuit breaker for tools and hosts that keep answering 429 or timing out."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.engine.guard_hooks import guard_hook_settings
from slack_cli_agent.guard import hookkit, tool_circuit
from slack_cli_agent.guard.posttool import circuit_record
from slack_cli_agent.guard.pretool import circuit_guard

TOOL = "mcp__search__snippet_search"
TIMEOUT = 'MCP server "search" tool "snippet_search" timed out after 10s'
LIMITED = "Request failed with status code 429"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


def _data(tool: str = TOOL, **tool_input: Any) -> dict[str, Any]:
    return {"tool_name": tool, "tool_input": tool_input, "session_id": "s1"}


def _fail(tmp_path: Path, clock: Clock, error: str, data: dict[str, Any] | None = None) -> None:
    payload = {**(data or _data()), "hook_event_name": "PostToolUseFailure", "error": error}
    circuit_record.handle(payload, {hookkit.STATE_DIR_ENV: str(tmp_path)}, clock)


def _succeed(tmp_path: Path, clock: Clock, data: dict[str, Any] | None = None, response: Any = "ok") -> None:
    payload = {**(data or _data()), "hook_event_name": "PostToolUse", "tool_response": response}
    circuit_record.handle(payload, {hookkit.STATE_DIR_ENV: str(tmp_path)}, clock)


def _denial(tmp_path: Path, clock: Clock, data: dict[str, Any] | None = None) -> str | None:
    call = hookkit.Call(data or _data(), env={hookkit.STATE_DIR_ENV: str(tmp_path)})
    result = circuit_guard.check(call, clock)
    return None if result is None else result.deny


@pytest.mark.parametrize("error", [TIMEOUT, LIMITED])
def test_two_failures_in_a_row_open_the_circuit(tmp_path: Path, clock: Clock, error: str) -> None:
    _fail(tmp_path, clock, error)
    assert _denial(tmp_path, clock) is None
    _fail(tmp_path, clock, error)
    reason = _denial(tmp_path, clock)
    assert reason is not None
    assert TOOL in reason and "60초" in reason and "다른 도구" in reason


def test_retry_after_opens_at_once_for_that_long(tmp_path: Path, clock: Clock) -> None:
    _fail(tmp_path, clock, "HTTP 429 Too Many Requests. Retry-After: 30")
    reason = _denial(tmp_path, clock)
    assert reason is not None and "30초" in reason
    clock.now += 31
    assert _denial(tmp_path, clock) is None


def test_retry_after_is_capped(tmp_path: Path, clock: Clock) -> None:
    _fail(tmp_path, clock, "429 Too Many Requests, retry after 86400 seconds")
    clock.now += tool_circuit.MAX_COOLDOWN_SEC + 1
    assert _denial(tmp_path, clock) is None


def test_retry_after_as_a_date(tmp_path: Path, clock: Clock) -> None:
    clock.now = 1_700_000_000.0  # Tue, 14 Nov 2023 22:13:20 GMT
    _fail(tmp_path, clock, "HTTP 429\nRetry-After: Tue, 14 Nov 2023 22:14:05 GMT")
    reason = _denial(tmp_path, clock)
    assert reason is not None and "45초" in reason


def test_half_open_lets_one_probe_through_and_success_closes(tmp_path: Path, clock: Clock) -> None:
    _fail(tmp_path, clock, LIMITED)
    _fail(tmp_path, clock, LIMITED)
    clock.now += tool_circuit.DEFAULT_COOLDOWN_SEC + 1
    assert _denial(tmp_path, clock) is None
    assert "시험 호출" in str(_denial(tmp_path, clock))
    _succeed(tmp_path, clock)
    assert _denial(tmp_path, clock) is None
    _fail(tmp_path, clock, LIMITED)
    assert _denial(tmp_path, clock) is None


def test_failed_probe_opens_again(tmp_path: Path, clock: Clock) -> None:
    _fail(tmp_path, clock, TIMEOUT)
    _fail(tmp_path, clock, TIMEOUT)
    clock.now += tool_circuit.DEFAULT_COOLDOWN_SEC + 1
    assert _denial(tmp_path, clock) is None
    _fail(tmp_path, clock, TIMEOUT)
    assert _denial(tmp_path, clock) is not None


def test_a_probe_that_never_reports_does_not_stay_blocked(tmp_path: Path, clock: Clock) -> None:
    _fail(tmp_path, clock, TIMEOUT)
    _fail(tmp_path, clock, TIMEOUT)
    clock.now += tool_circuit.DEFAULT_COOLDOWN_SEC + 1
    assert _denial(tmp_path, clock) is None
    clock.now += tool_circuit.PROBE_SEC + 1
    assert _denial(tmp_path, clock) is None


@pytest.mark.parametrize("break_with", ["success", "other error", "long pause"])
def test_only_consecutive_failures_count(tmp_path: Path, clock: Clock, break_with: str) -> None:
    _fail(tmp_path, clock, TIMEOUT)
    if break_with == "success":
        _succeed(tmp_path, clock)
    elif break_with == "other error":
        _fail(tmp_path, clock, "invalid argument: limit")
    else:
        clock.now += tool_circuit.STALE_SEC + 1
    _fail(tmp_path, clock, TIMEOUT)
    assert _denial(tmp_path, clock) is None


def test_interrupted_call_is_not_counted(tmp_path: Path, clock: Clock) -> None:
    for _ in range(2):
        _fail(tmp_path, clock, TIMEOUT, {**_data(), "is_interrupt": True})
    assert _denial(tmp_path, clock) is None


def test_web_fetch_and_curl_share_one_host(tmp_path: Path, clock: Clock) -> None:
    fetch = _data("WebFetch", url="https://api.papers.example/works?q=a")
    _fail(tmp_path, clock, LIMITED, fetch)
    _fail(tmp_path, clock, "Exit code 22\ncurl: (22) The requested URL returned error: 429",
          _data("Bash", command="curl -sf https://api.papers.example/works?q=b"))
    reason = _denial(tmp_path, clock, _data("WebFetch", url="https://api.papers.example/other"))
    assert reason is not None and "api.papers.example" in reason
    assert _denial(tmp_path, clock, _data("WebFetch", url="https://other.example/")) is None


@pytest.mark.parametrize("error", [
    "Exit code 28\ncurl: (28) Operation timed out after 10001 milliseconds",
    "Exit code 143\nCommand timed out after 2m 0s",
    "Exit code 1\nHTTP/2 429\nretry-after: 20",
])
def test_curl_failure_forms(tmp_path: Path, clock: Clock, error: str) -> None:
    data = _data("Bash", command="curl -si https://api.papers.example/x")
    _fail(tmp_path, clock, error, data)
    _fail(tmp_path, clock, error, data)
    assert _denial(tmp_path, clock, data) is not None


def test_words_in_the_output_of_a_failed_shell_fetch_are_not_a_failure(tmp_path: Path, clock: Clock) -> None:
    data = _data("Bash", command="curl -s https://api.papers.example/x | grep -q ok")
    for _ in range(3):
        _fail(tmp_path, clock, 'Exit code 1\n{"note": "the job timed out, rate limit exceeded, status 429"}', data)
    assert _denial(tmp_path, clock, data) is None


def test_a_successful_fetch_of_text_that_quotes_an_error_is_not_a_failure(tmp_path: Path, clock: Clock) -> None:
    data = _data("Bash", command="curl -s https://api.papers.example/client.py")
    for _ in range(3):
        _succeed(tmp_path, clock, data, {"stdout": "# wget prints ERROR 429, curl returned error: 429"})
    assert _denial(tmp_path, clock, data) is None


def test_curl_that_prints_a_429_status_line_is_a_failure(tmp_path: Path, clock: Clock) -> None:
    data = _data("Bash", command="curl -si https://api.papers.example/x")
    _succeed(tmp_path, clock, data, {"stdout": "HTTP/2 429 \r\nretry-after: 40\r\n\r\n", "stderr": ""})
    assert "40초" in str(_denial(tmp_path, clock, data))


@pytest.mark.parametrize("data", [
    _data("Bash", command="pytest tests/test_429.py"),
    _data("Bash", command="curl https://a.example/x https://b.example/y"),
    _data("Grep", pattern="timeout"),
])
def test_calls_without_one_target_are_left_alone(tmp_path: Path, clock: Clock, data: dict[str, Any]) -> None:
    for _ in range(3):
        _fail(tmp_path, clock, "Exit code 28\ntimed out", data)
    assert _denial(tmp_path, clock, data) is None


def test_no_state_directory_means_no_breaker(clock: Clock) -> None:
    payload = {**_data(), "hook_event_name": "PostToolUseFailure", "error": TIMEOUT}
    circuit_record.handle(payload, {}, clock)
    assert circuit_guard.check(hookkit.Call(_data(), env={}), clock) is None


def test_the_hooks_work_as_processes(tmp_path: Path) -> None:
    env = {hookkit.STATE_DIR_ENV: str(tmp_path)}
    payload = {**_data(), "hook_event_name": "PostToolUseFailure",
               "error": "HTTP 429 Too Many Requests. Retry-After: 120"}
    _, proc = run_hook(circuit_record.HOOK_SCRIPT, payload, env=env)
    assert proc.returncode == 0
    reply, proc = run_hook(circuit_guard.HOOK_SCRIPT, _data(), env=env)
    assert reply is not None and reply["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure"])
def test_the_recorder_is_registered_for(event: str) -> None:
    commands = [h["command"] for g in guard_hook_settings()["hooks"][event] for h in g["hooks"]]
    assert any(str(circuit_record.HOOK_SCRIPT) in command for command in commands)
