"""PreToolUse fetch_repeat_guard: a timed-out host or an already fetched URL is denied."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard.pretool import fetch_repeat_guard

AGENT = "a1b2c3"


def _use(tid: str, url: str, prompt: str = "p") -> dict[str, Any]:
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": tid, "name": "WebFetch", "input": {"url": url, "prompt": prompt}}]}}


def _result(tid: str, text: str, error: bool) -> dict[str, Any]:
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": error}]}}


def _session(tmp_path: Path, records: list[dict[str, Any]]) -> Path:
    session = tmp_path / "s1.jsonl"
    tmp_path.mkdir(parents=True, exist_ok=True)
    session.write_text("")
    own = tmp_path / "s1" / "subagents" / f"agent-{AGENT}.jsonl"
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text("".join(json.dumps(r) + "\n" for r in records))
    return session


def _call(session: Path, url: str, agent: str | None = AGENT, tool: str = "WebFetch",
          prompt: str = "p") -> dict[str, Any]:
    data: dict[str, Any] = {"tool_name": tool, "session_id": "s1", "transcript_path": str(session),
                            "tool_input": {"url": url, "prompt": prompt}}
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
    assert _denied(_call(session, "https://ok.example./a#top")) is not None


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


def _bash(tid: str, command: str) -> dict[str, Any]:
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": command}}]}}


def _bash_call(session: Path, command: str) -> dict[str, Any]:
    return {"tool_name": "Bash", "session_id": "s1", "transcript_path": str(session),
            "tool_input": {"command": command}, "agent_id": AGENT}


MCK = "https://www.mckinsey.com/capabilities/the-state-of-ai"
BROWSER = "node /x/skills/browser/scripts/browser.mjs"


def _failed_fetch_session(tmp_path: Path) -> Path:
    return _session(tmp_path, [_use("t1", MCK), _result("t1", "timeout of 60000ms exceeded", True)])


def test_curl_of_a_host_webfetch_could_not_reach_is_denied(tmp_path: Path) -> None:
    reason = _denied(_bash_call(_failed_fetch_session(tmp_path), f"curl -sL --max-time 10 '{MCK}' | head"))
    assert reason is not None and "mckinsey.com" in reason and "접근 불가" in reason


def test_browser_open_of_such_a_host_is_denied(tmp_path: Path) -> None:
    session = _failed_fetch_session(tmp_path)
    assert _denied(_bash_call(session, f"{BROWSER} open {MCK}")) is not None
    assert _denied(_bash_call(session, f"{BROWSER} goto \"{MCK}\"")) is not None


def test_archive_url_counts_as_the_original_host(tmp_path: Path) -> None:
    session = _failed_fetch_session(tmp_path)
    assert _denied(_bash_call(session, f"curl -s https://web.archive.org/web/2026/{MCK}")) is not None
    assert _denied(_call(session, f"https://web.archive.org/web/2026/{MCK}")) is not None


def test_unable_to_fetch_marks_the_host(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://www.reuters.com/a"),
                                  _result("t1", "Claude Code is unable to fetch from www.reuters.com", True)])
    assert _denied(_call(session, "https://www.reuters.com/b")) is not None
    assert _denied(_bash_call(session, "curl -s https://www.reuters.com/c")) is not None


@pytest.mark.slow
def test_curl_exit_codes_mark_the_host_for_every_tool(tmp_path: Path) -> None:
    for code in (28, 7, 6):
        session = _session(tmp_path / str(code), [_bash("c1", "curl -sL --max-time 10 https://slow.example/a"),
                                                   _result("c1", f"Exit code {code}\n000", True)])
        assert _denied(_call(session, "https://slow.example/b")) is not None
        assert _denied(_bash_call(session, "wget -q https://slow.example/b")) is not None
        assert _denied(_bash_call(session, f"{BROWSER} open https://slow.example/b")) is not None


def test_browser_navigation_timeout_marks_the_host(tmp_path: Path) -> None:
    session = _session(tmp_path, [_bash("b1", f"{BROWSER} open https://slow.example/a"),
                                  _result("b1", "Exit code 1\n오류: page.goto: Timeout 10000ms exceeded.", True)])
    assert _denied(_call(session, "https://slow.example/b")) is not None
    assert _denied(_bash_call(session, "curl -s https://slow.example/b")) is not None


def test_other_host_passes_for_every_tool(tmp_path: Path) -> None:
    session = _failed_fetch_session(tmp_path)
    assert _denied(_call(session, "https://other.example/a")) is None
    assert _denied(_bash_call(session, "curl -s https://other.example/a")) is None
    assert _denied(_bash_call(session, f"{BROWSER} open https://other.example/a")) is None
    assert _denied(_bash_call(session, "curl -s https://web.archive.org/web/2026/https://other.example/a")) is None


def test_curl_that_answered_does_not_mark_the_host(tmp_path: Path) -> None:
    for text, error in (("Exit code 22\ncurl: (22) The requested URL returned error: 404", True), ("<html>", False)):
        session = _session(tmp_path / str(error),
                           [_bash("c1", "curl -sf https://ok.example/a"), _result("c1", text, error)])
        assert _denied(_call(session, "https://ok.example/b")) is None
        assert _denied(_bash_call(session, "curl -s https://ok.example/b")) is None


def test_other_commands_failing_do_not_mark_hosts(tmp_path: Path) -> None:
    session = _session(tmp_path, [_bash("g1", "git ls-remote https://slow.example/r.git"),
                                  _result("g1", "Exit code 28\nfatal", True),
                                  _bash("b1", f"{BROWSER} click e22"),
                                  _result("b1", "Exit code 1\nTimeout 15000ms exceeded", True)])
    assert _denied(_bash_call(session, "curl -s https://slow.example/a")) is None


def test_non_fetch_bash_with_the_failed_host_passes(tmp_path: Path) -> None:
    session = _failed_fetch_session(tmp_path)
    assert _denied(_bash_call(session, "echo https://www.mckinsey.com/x >> notes.txt")) is None
    assert _denied(_bash_call(session, "git clone https://www.mckinsey.com/x.git")) is None


def test_local_addresses_are_never_marked(tmp_path: Path) -> None:
    session = _session(tmp_path, [_bash("c1", "curl -s http://localhost:8080/x"), _result("c1", "Exit code 7", True),
                                  _bash("c2", "curl -s http://192.0.2.1/x"), _result("c2", "Exit code 28", True)])
    assert _denied(_bash_call(session, "curl -s http://localhost:8080/y")) is None
    assert _denied(_bash_call(session, "curl -s http://192.0.2.1/y")) is None


def test_failure_in_an_earlier_turn_does_not_count(tmp_path: Path) -> None:
    session = tmp_path / "s1.jsonl"
    old = [_human("first"), _bash("c1", "curl -s https://slow.example/a"), _result("c1", "Exit code 28", True)]
    data = _bash_call(session, "curl -s https://slow.example/b")
    del data["agent_id"]
    session.write_text("".join(json.dumps(r) + "\n" for r in [*old, _human("second")]))
    assert _denied(data) is None
    session.write_text("".join(json.dumps(r) + "\n" for r in old))
    assert _denied(data) is not None


def test_malformed_url_in_a_command_passes(tmp_path: Path) -> None:
    session = _failed_fetch_session(tmp_path)
    assert _denied(_bash_call(session, "curl -s 'http://[bad/x' https://other.example/a")) is None


def test_failed_command_with_several_hosts_marks_none(tmp_path: Path) -> None:
    session = _session(tmp_path, [_bash("c1", "for u in https://a.example/x https://b.example/y; do curl -s $u; done"),
                                  _result("c1", "Exit code 28", True)])
    assert _denied(_bash_call(session, "curl -s https://a.example/x")) is None
    assert _denied(_bash_call(session, "curl -s https://b.example/y")) is None


def test_shell_variable_host_is_not_a_host(tmp_path: Path) -> None:
    session = _session(tmp_path, [_bash("c1", "curl -s https://$HOST/x"), _result("c1", "Exit code 28", True)])
    assert _denied(_bash_call(session, "curl -s https://$HOST/y")) is None


def test_range_query_change_passes(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://ok.example/list?offset=0"), _result("t1", "page", False)])
    assert _denied(_call(session, "https://ok.example/list?offset=100")) is None
    assert _denied(_call(session, "https://ok.example/list?page=2")) is None
    assert _denied(_call(session, "https://ok.example/list?offset=0")) is not None


def test_fragment_change_passes(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://ok.example/doc#a"), _result("t1", "page", False)])
    assert _denied(_call(session, "https://ok.example/doc#b")) is None


def test_other_prompt_on_same_url_passes(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://ok.example/a", "summary"), _result("t1", "page", False)])
    assert _denied(_call(session, "https://ok.example/a", prompt="list the prices")) is None


def test_same_url_and_prompt_is_still_denied(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://ok.example/a", "summary"), _result("t1", "page", False)])
    assert _denied(_call(session, "https://ok.example/a", prompt="summary")) is not None


def test_timed_out_host_still_denies_other_prompt_and_query(tmp_path: Path) -> None:
    session = _session(tmp_path, [_use("t1", "https://slow.example/a?page=1", "x"),
                                  _result("t1", "timeout of 60000ms exceeded", True)])
    assert _denied(_call(session, "https://slow.example/a?page=2", prompt="y")) is not None
