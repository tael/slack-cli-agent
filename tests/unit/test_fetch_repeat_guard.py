"""PreToolUse fetch_repeat_guard: a timed-out host or an already fetched URL is denied."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hook_support import run_hook

from slack_cli_agent.guard.pretool import fetch_repeat_guard

AGENT = "a1b2c3"


def _use(tid: str, url: str) -> dict[str, Any]:
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": tid, "name": "WebFetch", "input": {"url": url, "prompt": "p"}}]}}


def _result(tid: str, text: str, error: bool) -> dict[str, Any]:
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": error}]}}


def _human(text: str) -> dict[str, Any]:
    return {"type": "user", "message": {"role": "user", "content": text}}


def _session(tmp_path: Path, records: list[dict[str, Any]]) -> Path:
    session = tmp_path / "s1.jsonl"
    session.write_text("")
    own = tmp_path / "s1" / "subagents" / f"agent-{AGENT}.jsonl"
    own.parent.mkdir(parents=True)
    own.write_text("".join(json.dumps(r) + "\n" for r in records))
    return session


def _call(session: Path, url: str, agent: str | None = AGENT, tool: str = "WebFetch") -> dict[str, Any]:
    data: dict[str, Any] = {"tool_name": tool, "session_id": "s1", "transcript_path": str(session),
                            "tool_input": {"url": url, "prompt": "p"}}
    if agent:
        data["agent_id"] = agent
    return data


def _denied(data: dict[str, Any]) -> str | None:
    result, proc = run_hook(fetch_repeat_guard.HOOK_SCRIPT, data)
    assert proc.returncode == 0
    return None if result is None else result["hookSpecificOutput"]["permissionDecisionReason"]


def test_other_page_on_a_timed_out_host_is_denied(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://www.slow.example/a"),
                                  _result("t1", "timeout of 60000ms exceeded", True)])
    reason = _denied(_call(session, "https://slow.example/b"))
    assert reason is not None and "slow.example" in reason


def test_silent_host_counts_as_timed_out(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://slow.example/a"),
                                  _result("t1", "No data for 30s. The site or this network isn't answering.", True)])
    assert _denied(_call(session, "https://slow.example/c")) is not None


def test_url_already_fetched_is_denied(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://ok.example/a"), _result("t1", "page", False)])
    assert _denied(_call(session, "https://ok.example/a")) is not None


def test_new_page_on_a_working_host_passes(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://ok.example/a"), _result("t1", "page", False)])
    assert _denied(_call(session, "https://ok.example/b")) is None


def test_host_that_failed_without_timeout_passes(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://x.example/a"), _result("t1", "HTTP 403", True)])
    assert _denied(_call(session, "https://x.example/a")) is None


def test_other_agents_fetched_url_does_not_count(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://ok.example/a"), _result("t1", "page", False)])
    other = tmp_path / "s1" / "subagents" / "agent-other.jsonl"
    other.write_text("")
    assert _denied(_call(session, "https://ok.example/a", agent="other")) is None


def test_timeout_in_another_worker_of_the_request_is_denied(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://slow.example/a"),
                                  _result("t1", "timeout of 60000ms exceeded", True)])
    session.write_text(json.dumps(_stamped(_human("go"), "2000-01-01T00:00:00Z")) + "\n")
    (tmp_path / "s1" / "subagents" / "agent-other.jsonl").write_text("")
    reason = _denied(_call(session, "https://slow.example/b", agent="other"))
    assert reason is not None and "slow.example" in reason
    assert _denied(_call(session, "https://slow.example/b", agent=None)) is not None


def _stamped(record: dict[str, Any], stamp: str) -> dict[str, Any]:
    return {**record, "timestamp": stamp}


def test_timeout_from_an_earlier_request_does_not_count(tmp_path: Path) -> None:
    session = _session(tmp_path, [_stamped(_use("t1", "https://slow.example/a"), "2026-12-17T01:00:00Z"),
                                  _stamped(_result("t1", "timeout of 60000ms exceeded", True), "2026-12-17T01:01:00Z")])
    session.write_text(json.dumps(_stamped(_human("next"), "2026-12-17T02:00:00Z")) + "\n")
    (tmp_path / "s1" / "subagents" / "agent-other.jsonl").write_text("")
    assert _denied(_call(session, "https://slow.example/b", agent="other")) is None


def _bash(session: Path, command: str, agent: str = AGENT) -> dict[str, Any]:
    return {"tool_name": "Bash", "session_id": "s1", "transcript_path": str(session),
            "agent_id": agent, "tool_input": {"command": command}}


def test_curl_and_browser_to_a_timed_out_host_are_denied(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://www.slow.example/a"),
                                  _result("t1", "No data for 30s.", True)])
    for command in ("curl -sL --max-time 40 -A 'UA' https://www.slow.example/b -o x.html",
                    "cd /tmp && timeout 60 curl -s https://slow.example/e",
                    "bash -c 'curl -s https://slow.example/f'",
                    "U=https://slow.example/c; wget -q https://slow.example/c",
                    "node ~/skills/browser/scripts/browser.mjs open https://slow.example/d"):
        assert _denied(_bash(session, command)) is not None, command


def test_other_hosts_and_non_network_commands_pass(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://slow.example/a"),
                                  _result("t1", "timeout of 60000ms exceeded", True)])
    for command in ("curl -s https://web.archive.org/web/2026/https://slow.example/a",
                    "echo https://slow.example/a",
                    "echo 'x; curl https://slow.example/a'",
                    "curl -s https://fast.example/a --referer https://slow.example/a",
                    "curl -s -H 'X: 1' -d https://slow.example/a https://fast.example/b",
                    "grep -c slow.example notes.md"):
        assert _denied(_bash(session, command)) is None, command


def test_equivalent_url_counts_as_fetched(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://OK.example:443/a#top"), _result("t1", "page", False)])
    assert _denied(_call(session, "https://ok.example./a")) is not None


def test_long_subagent_record_is_read_whole(tmp_path: Path) -> None:
    filler = [_use(f"f{i}", f"https://ok.example/p{i}") for i in range(4000)]
    session = _session(tmp_path, [_use("t1", "https://slow.example/a"),
                                  _result("t1", "timeout of 60000ms exceeded", True), *filler])
    own = tmp_path / "s1" / "subagents" / f"agent-{AGENT}.jsonl"
    assert own.stat().st_size > 600_000
    assert _denied(_call(session, "https://slow.example/b")) is not None


def test_main_session_counts_only_the_current_request(tmp_path: Path) -> None:
    session = tmp_path / "s1.jsonl"
    old = [_human("first"), _use("t1", "https://slow.example/a"), _result("t1", "timeout of 60000ms exceeded", True)]
    session.write_text("".join(json.dumps(r) + "\n" for r in old))
    assert _denied(_call(session, "https://slow.example/b", agent=None)) is not None
    session.write_text("".join(json.dumps(r) + "\n" for r in [*old, _human("second")]))
    assert _denied(_call(session, "https://slow.example/b", agent=None)) is None


def test_dispatcher_runs_the_guard(tmp_path: Path) -> None:
    from slack_cli_agent.guard.pretool import dispatch

    session = _session(tmp_path, [_use("t1", "https://slow.example/a"),
                                  _result("t1", "timeout of 60000ms exceeded", True)])
    result, proc = run_hook(dispatch.HOOK_SCRIPT, _call(session, "https://slow.example/b"))
    assert proc.returncode == 0
    assert result is not None
    assert "slow.example" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_non_fetch_tool_passes(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://ok.example/a"), _result("t1", "page", False)])
    assert _denied(_call(session, "https://ok.example/a", tool="Read")) is None


def test_subagent_record_without_timestamps_still_counts(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://slow.example/a"),
                                  _result("t1", "timeout of 60000ms exceeded", True)])
    session.write_text(json.dumps(_stamped(_human("go"), "2000-01-01T00:00:00Z")) + "\n")
    (tmp_path / "s1" / "subagents" / "agent-other.jsonl").write_text("")
    assert _denied(_call(session, "https://slow.example/b", agent="other")) is not None


def test_without_a_request_start_only_own_records_count(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://slow.example/a"),
                                  _result("t1", "timeout of 60000ms exceeded", True)])
    (tmp_path / "s1" / "subagents" / "agent-other.jsonl").write_text("")
    assert _denied(_call(session, "https://slow.example/b", agent="other")) is None
    assert _denied(_call(session, "https://slow.example/b")) is not None


def test_request_start_beyond_the_tail_is_found(tmp_path: Path) -> None:
    session = tmp_path / "s1.jsonl"
    filler = [_use(f"f{i}", f"https://ok.example/p{i}") for i in range(4000)]
    rows = [_human("go"), _use("t1", "https://slow.example/a"),
            _result("t1", "timeout of 60000ms exceeded", True), *filler]
    session.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert session.stat().st_size > 600_000
    assert _denied(_call(session, "https://slow.example/b", agent=None)) is not None
