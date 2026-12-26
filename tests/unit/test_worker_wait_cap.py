"""PreToolUse worker_wait_cap: a read-only worker past its wait cap is told to return."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.config.default_agents import default_agents
from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import dispatch, turn_budget, worker_wait_cap

START = 1_000_000.0


def _iso(offset: float) -> str:
    return datetime.fromtimestamp(START + offset, tz=UTC).isoformat().replace("+00:00", "Z")


def _worker(tmp_path: Path, calls: list[tuple[str, dict[str, Any]]], agent_id: str = "a1") -> Path:
    """A session transcript path whose subagent file holds a first record and the given calls."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    session = tmp_path / "s.jsonl"
    session.write_text("", encoding="utf-8")
    folder = tmp_path / "s" / "subagents"
    folder.mkdir(parents=True)
    rows: list[dict[str, Any]] = [{"type": "user", "timestamp": _iso(0), "message": {"content": "조회"}}]
    for name, tool_input in calls:
        rows.append({"type": "assistant", "timestamp": _iso(1), "message": {"content": [
            {"type": "tool_use", "id": "t", "name": name, "input": tool_input},
        ]}})
    (folder / f"agent-{agent_id}.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return session


def _call(
    session: Path, tool: str = "Read", tool_input: dict[str, Any] | None = None, agent_type: str = "analyst",
    agent_id: str | None = "a1",
) -> hookkit.Call:
    data: dict[str, Any] = {
        "tool_name": tool, "tool_input": tool_input or {"file_path": "/x"}, "transcript_path": str(session),
        "agent_type": agent_type,
    }
    if agent_id:
        data["agent_id"] = agent_id
    return hookkit.Call(data, env={})


CAP = worker_wait_cap.WORKER_WAIT_SEC


def test_slow_read_only_worker_is_cut_with_unconfirmed_instruction(tmp_path: Path) -> None:
    session = _worker(tmp_path, [("Read", {"file_path": "/a"})])
    elapsed = worker_wait_cap.cut(_call(session), START + CAP + 5)
    assert elapsed == CAP + 5
    reason = worker_wait_cap.REASON.format(elapsed=elapsed, cap=CAP)
    assert "미확인" in reason and "반환" in reason


def test_worker_inside_the_cap_is_not_cut(tmp_path: Path) -> None:
    session = _worker(tmp_path, [("Read", {"file_path": "/a"})])
    assert worker_wait_cap.cut(_call(session), START + CAP) is None


def test_worker_that_already_wrote_is_not_cut(tmp_path: Path) -> None:
    writes = [
        ("Edit", {"file_path": "/a"}),
        ("Bash", {"command": "git commit -m x"}),
        ("Bash", {"command": "echo a > f"}),
    ]
    for index, call in enumerate(writes):
        session = _worker(tmp_path / str(index), [call])
        assert worker_wait_cap.cut(_call(session), START + CAP * 10) is None


def test_write_call_itself_is_not_cut(tmp_path: Path) -> None:
    session = _worker(tmp_path, [("Read", {"file_path": "/a"})])
    assert worker_wait_cap.cut(_call(session, "Write", {"file_path": "/b"}), START + CAP * 10) is None
    assert worker_wait_cap.cut(_call(session, "Bash", {"command": "git push"}), START + CAP * 10) is None
    assert worker_wait_cap.cut(_call(session, "Bash", {"command": "git log"}), START + CAP * 10) is not None


def test_stash_listing_is_cut_and_stash_itself_is_not(tmp_path: Path) -> None:
    session = _worker(tmp_path, [("Read", {"file_path": "/a"})])
    late = START + CAP * 10
    for command in ("git stash list", "git stash show"):
        assert worker_wait_cap.cut(_call(session, "Bash", {"command": command}), late) is not None, command
    for command in ("git stash", "git stash pop"):
        assert worker_wait_cap.cut(_call(session, "Bash", {"command": command}), late) is None, command


def test_writer_types_and_main_calls_are_not_cut(tmp_path: Path) -> None:
    session = _worker(tmp_path, [("Read", {"file_path": "/a"})])
    late = START + CAP * 10
    for kind in ("handoff", "executor", "coder", "writer", "vault", "slack", ""):
        assert worker_wait_cap.cut(_call(session, agent_type=kind), late) is None
    assert worker_wait_cap.cut(_call(session, agent_id=None), late) is None


def test_missing_worker_transcript_is_not_cut(tmp_path: Path) -> None:
    session = tmp_path / "s.jsonl"
    session.write_text("", encoding="utf-8")
    assert worker_wait_cap.cut(_call(session), START + CAP * 10) is None


def test_agent_id_with_prefix_finds_the_transcript(tmp_path: Path) -> None:
    session = _worker(tmp_path, [], agent_id="abc")
    assert worker_wait_cap.cut(_call(session, agent_id="agent-abc"), START + CAP + 1) == CAP + 1


def test_guard_is_wired_into_the_dispatcher() -> None:
    assert "worker_wait_cap" in [name for name, _module, _bash in dispatch.ORDER]


def _bash(session: Path, env: dict[str, str] | None = None, **tool_input: Any) -> hookkit.Call:
    call = _call(session, "Bash", {"command": "curl -sL https://example.com", **tool_input}, agent_type="lookup")
    return hookkit.Call(call.data, env=env or {})


def _clamped_ms(call: hookkit.Call, elapsed: float) -> int | None:
    result = worker_wait_cap.clamp(call, START + elapsed)
    if result is None:
        return None
    assert result.updated_input is not None
    return int(result.updated_input["timeout"])


def test_call_that_would_outrun_the_cap_is_clamped_to_what_is_left(tmp_path: Path) -> None:
    session = _worker(tmp_path, [])
    assert _clamped_ms(_bash(session, timeout=120_000), 3) == (CAP - 3) * 1000
    assert _clamped_ms(_bash(session), 3) == (CAP - 3) * 1000


def test_call_ending_inside_the_cap_is_left_alone(tmp_path: Path) -> None:
    session = _worker(tmp_path, [])
    assert _clamped_ms(_bash(session, timeout=30_000), 3) is None
    assert _clamped_ms(_bash(session, env={"BASH_DEFAULT_TIMEOUT_MS": "20000"}), 3) is None


def test_call_near_the_cap_keeps_a_usable_timeout(tmp_path: Path) -> None:
    session = _worker(tmp_path, [])
    assert _clamped_ms(_bash(session), CAP - 1) == worker_wait_cap.MIN_CALL_SEC * 1000


def test_calls_the_cap_does_not_cover_are_not_clamped(tmp_path: Path) -> None:
    session = _worker(tmp_path, [])
    assert _clamped_ms(_bash(session, run_in_background=True), 3) is None
    assert _clamped_ms(_bash(session, command="git push"), 3) is None
    assert _clamped_ms(_call(session, "Bash", {"command": "ls"}, agent_type="coder"), 3) is None
    assert _clamped_ms(_call(session), 3) is None
    wrote = _worker(tmp_path / "wrote", [("Edit", {"file_path": "/a"})])
    assert _clamped_ms(_bash(wrote), 3) is None


def test_clamp_never_exceeds_what_the_turn_has_left(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = _worker(tmp_path, [])
    monkeypatch.setattr("time.time", lambda: START + 3)
    left = turn_budget.WORKER_WRAPUP_SEC + 40
    env = {"TURN_DEADLINE": str(START + 3 + left)}
    reply = hookkit.run_guards(
        [g for g in dispatch.guards() if g.name in ("turn_budget", "worker_wait_cap")], _bash(session, env=env),
    )
    assert reply is not None
    assert reply["hookSpecificOutput"]["updatedInput"]["timeout"] == 40_000


@pytest.mark.parametrize("kind", sorted(worker_wait_cap.READ_ONLY_TYPES))
def test_read_only_worker_definition_states_the_enforced_cap(kind: str) -> None:
    """A worker planning for a longer limit than the guard's starts calls that get refused."""
    limits = default_agents()[kind].prompt.split("## 상한")[1].split("\n## ")[0]
    assert f"{CAP}초" in limits
    assert "분 이내" not in limits


def test_clamp_note_says_a_timeout_ends_every_tool_not_just_a_retry(tmp_path: Path) -> None:
    result = worker_wait_cap.clamp(_bash(_worker(tmp_path, [])), START + 3)
    assert result is not None and result.context is not None
    assert "다른 도구" in result.context


def test_parallel_calls_after_a_timed_out_clamp_are_each_refused(tmp_path: Path) -> None:
    session = _worker(tmp_path, [("Bash", {"command": "slack-cli-agent agy-run 'q'"})])
    for url in ("https://a.example", "https://b.example", "https://c.example"):
        call = _call(session, "WebFetch", {"url": url, "prompt": "p"}, agent_type="lookup")
        assert worker_wait_cap.cut(call, START + CAP + 5) == CAP + 5
