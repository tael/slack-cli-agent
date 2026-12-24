"""PreToolUse worker_wait_cap: a read-only worker past its wait cap is told to return."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import dispatch, worker_wait_cap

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
