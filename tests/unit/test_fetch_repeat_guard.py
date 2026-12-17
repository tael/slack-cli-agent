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


def test_other_agents_history_does_not_count(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://slow.example/a"),
                                  _result("t1", "timeout of 60000ms exceeded", True)])
    other = tmp_path / "s1" / "subagents" / "agent-other.jsonl"
    other.write_text(json.dumps(_use("t9", "https://ok.example/x")) + "\n")
    session.write_text("".join(json.dumps(r) + "\n" for r in [
        _use("t1", "https://slow.example/a"), _result("t1", "timeout of 60000ms exceeded", True)]))
    assert _denied(_call(session, "https://slow.example/b", agent="other")) is None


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


def _human(text: str) -> dict[str, Any]:
    return {"type": "user", "message": {"role": "user", "content": text}}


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
    assert _denied(_call(session, "https://ok.example/a", tool="Bash")) is None
