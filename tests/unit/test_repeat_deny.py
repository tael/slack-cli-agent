"""Repeated denials of one guard in one turn get a stop notice from the shared runner."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from slack_cli_agent.guard import hookkit, repeat_deny
from slack_cli_agent.guard.pretool import profile_edit_guard


def _reason(tmp_path: Path, turn: str, session: str = "s1", agent: str = "") -> str:
    env = {"SCA_STATE_DIR": str(tmp_path), "TURN_ID": turn}
    command = "slack-cli-agent profile get --profile a"
    data = {"session_id": session, "tool_name": "Bash", "tool_input": {"command": command}}
    if agent:
        data["agent_id"] = agent
    guards = [hookkit.Guard(profile_edit_guard.NAME, profile_edit_guard.check)]
    reply: Any = hookkit.run_guards(guards, hookkit.Call(data, env))
    return str(reply["hookSpecificOutput"]["permissionDecisionReason"])


def test_first_denials_carry_no_notice_and_the_third_does(tmp_path: Path) -> None:
    first = _reason(tmp_path, "C1:1.0")
    second = _reason(tmp_path, "C1:1.0")
    third = _reason(tmp_path, "C1:1.0")
    assert first.startswith(profile_edit_guard.MARKER)
    assert second.startswith(profile_edit_guard.MARKER)
    assert third.startswith("[같은 가드가 이 턴에서 2번")
    assert profile_edit_guard.MARKER in third


def test_other_turn_or_session_starts_clean(tmp_path: Path) -> None:
    for _ in range(3):
        _reason(tmp_path, "C1:1.0")
    assert _reason(tmp_path, "C1:2.0").startswith(profile_edit_guard.MARKER)
    assert _reason(tmp_path, "C1:1.0", session="s2").startswith(profile_edit_guard.MARKER)


def test_each_worker_counts_only_its_own_denials(tmp_path: Path) -> None:
    _reason(tmp_path, "C1:1.0", agent="a1")
    _reason(tmp_path, "C1:1.0", agent="a2")
    assert _reason(tmp_path, "C1:1.0", agent="a3").startswith(profile_edit_guard.MARKER)
    assert _reason(tmp_path, "C1:1.0").startswith(profile_edit_guard.MARKER)


def test_a_worker_repeating_gets_the_notice(tmp_path: Path) -> None:
    _reason(tmp_path, "C1:1.0", agent="a1")
    _reason(tmp_path, "C1:1.0", agent="a1")
    assert _reason(tmp_path, "C1:1.0", agent="a1").startswith("[같은 가드가 이 턴에서 2번")


def test_log_tail_is_bounded(tmp_path: Path, monkeypatch: Any) -> None:
    log = tmp_path / hookkit.GUARD_LOG_FILE
    row = {"decision": "deny", "guard": "g", "session": "s", "turn": "t"}
    log.write_text((json.dumps(row) + "\n") * 5000, encoding="utf-8")
    monkeypatch.setattr(repeat_deny, "LOG_TAIL_BYTES", 200)
    assert repeat_deny.prior_denials(log, "s", "g", "t") <= 4


def test_missing_log_or_session_counts_zero(tmp_path: Path) -> None:
    assert repeat_deny.prior_denials(None, "s", "g", "t") == 0
    assert repeat_deny.prior_denials(tmp_path / "none.jsonl", "s", "g", "t") == 0
    assert repeat_deny.prior_denials(tmp_path / "none.jsonl", None, "g", "t") == 0


def test_is_denial_still_recognises_a_repeat_notice() -> None:
    text = "PreToolUse:Bash hook error: " + repeat_deny.REPEAT_PREFIX.format(count=2) + "[마커] 본문"
    assert hookkit.is_denial(text, "[마커]")
