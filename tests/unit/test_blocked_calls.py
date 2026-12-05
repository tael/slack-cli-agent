"""ClaudeTranscriptReader.turn_blocked_calls: 차단된 도구 호출을 입력·사유와 함께 읽는다."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from slack_cli_agent.engine.transcript import ClaudeTranscriptReader, claude_project_slug


def _line(ts: float, role: str, content) -> str:
    stamp = datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")
    return json.dumps({"type": role, "timestamp": stamp, "message": {"role": role, "content": content}})


def _reader(tmp_path: Path, rows: list[str]) -> ClaudeTranscriptReader:
    workdir = tmp_path / "work"
    workdir.mkdir(exist_ok=True)
    folder = tmp_path / ".claude" / "projects" / claude_project_slug(workdir)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "s1.jsonl").write_text("\n".join(rows))
    return ClaudeTranscriptReader(workdir, home=tmp_path)


def _use(i: str, name: str, tool_input: dict) -> dict:
    return {"type": "tool_use", "id": i, "name": name, "input": tool_input}


def _res(i: str, text, *, error: bool) -> dict:
    return {"type": "tool_result", "tool_use_id": i, "is_error": error, "content": text}


def test_blocked_call_carries_tool_input_and_reason(tmp_path: Path) -> None:
    reason = "Claude requested permissions to use Write, but you haven't granted it yet."
    rows = [
        _line(201, "assistant", [_use("a", "Write", {"file_path": "/x/.slack_bot_token", "content": "v"})]),
        _line(202, "user", [_res("a", reason, error=True)]),
    ]
    blocked = _reader(tmp_path, rows).turn_blocked_calls("s1", 150)
    assert blocked is not None
    assert len(blocked) == 1
    call = blocked[0]
    assert call.tool == "Write"
    assert call.tool_input == {"file_path": "/x/.slack_bot_token", "content": "v"}
    assert "haven't granted" in call.reason
    assert call.resolved is False


def test_block_followed_by_successful_call_is_resolved(tmp_path: Path) -> None:
    rows = [
        _line(201, "assistant", [_use("a", "Bash", {"command": "x"}), _use("b", "Agent", {})]),
        _line(202, "user", [
            _res("a", "PreToolUse:Bash [위임 갈래] 이 조회를 작업자에게 맡긴다", error=True),
            _res("b", "done", error=False),
        ]),
    ]
    blocked = _reader(tmp_path, rows).turn_blocked_calls("s1", 150)
    assert blocked is not None
    assert len(blocked) == 1
    assert blocked[0].tool == "Bash"
    assert blocked[0].resolved is True


def test_ordinary_failure_is_not_a_block(tmp_path: Path) -> None:
    rows = [
        _line(201, "assistant", [_use("a", "Bash", {"command": "x"})]),
        _line(202, "user", [_res("a", "Exit code 1\nPermission denied", error=True)]),
    ]
    assert _reader(tmp_path, rows).turn_blocked_calls("s1", 150) == ()


def test_deny_rule_phrases_count_as_blocks(tmp_path: Path) -> None:
    rows = [
        _line(201, "assistant", [_use("a", "Bash", {"command": "x"})]),
        _line(202, "user", [_res("a", "Permission to use Bash has been denied", error=True)]),
    ]
    blocked = _reader(tmp_path, rows).turn_blocked_calls("s1", 150)
    assert blocked is not None and len(blocked) == 1 and blocked[0].resolved is False


def test_sidechain_and_missing(tmp_path: Path) -> None:
    side = json.loads(_line(203, "assistant", [_use("s", "Edit", {})]))
    side["isSidechain"] = True
    rows = [
        _line(201, "assistant", [_use("a", "Write", {})]),
        _line(202, "user", [_res("a", "hook denied", error=True)]),
        json.dumps(side),
    ]
    blocked = _reader(tmp_path, rows).turn_blocked_calls("s1", 150)
    assert blocked is not None and [b.tool for b in blocked] == ["Write"]
    assert _reader(tmp_path, ["{}"]).turn_blocked_calls("missing", 0) is None
