"""Tests for guard/pretool/serial_read_guard.py.

Like the other guard tests, it runs a real subprocess to cover the hook protocol
(stdin, exit 0, stdout JSON); the judging rule is checked lightly by calling judge() directly.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from slack_cli_agent.engine.guard_hooks import guard_hook_settings
from slack_cli_agent.guard.hookkit import Response, Use
from slack_cli_agent.guard.pretool import serial_read_guard as srg

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"


def _assistant(message_id: str, *uses: tuple[str, str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "id": message_id,
            "content": [{"type": "tool_use", "id": i, "name": n, "input": inp} for i, n, inp in uses],
        },
    }


def _result(tool_use_id: str, text: str = "ok") -> dict[str, Any]:
    return {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": tool_use_id, "content": text}]},
    }


def _human(text: str = "조사해 줘") -> dict[str, Any]:
    return {"type": "user", "message": {"content": text}}


def _singles(n: int, start: int = 0) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for i in range(start, start + n):
        records += [_assistant(f"m{i}", (f"t{i}", "Read", {"file_path": f"/f{i}"})), _result(f"t{i}")]
    return records


def _running_script_call(script_id: str, use_id: str, name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    """The row Claude Code writes before it runs a call a REPL script made."""
    block = {"type": "tool_use", "id": use_id, "name": name, "input": tool_input}
    return {"type": "host-row", "ranByToolUseId": script_id, "block": block}


def _ended_script_call(
    script_id: str, use_id: str, name: str, tool_input: dict[str, Any], text: str = "ok",
) -> list[dict[str, Any]]:
    """The rows written for the same call once the script has ended."""
    return [{**_assistant(f"own-{use_id}", (use_id, name, tool_input)), "ranByToolUseId": script_id},
            _result(use_id, text)]


def _ended_script(script_id: str, lookups: int) -> list[dict[str, Any]]:
    inputs = [(f"{script_id}-{i}", {"file_path": f"/{script_id}/{i}"}) for i in range(lookups)]
    return [
        *[_running_script_call(script_id, use_id, "Read", given) for use_id, given in inputs],
        _assistant(f"m-{script_id}", (script_id, "REPL", {"code": "..."})), _result(script_id),
        *[row for use_id, given in inputs for row in _ended_script_call(script_id, use_id, "Read", given)],
    ]


def _write(path: Path, records: list[dict[str, Any]]) -> None:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")


def run_guard(
    path: Path, tool_use_id: str, name: str, tool_input: dict[str, Any], env: dict[str, str] | None = None
) -> tuple[dict[str, Any] | None, subprocess.CompletedProcess[str]]:
    full_env = dict(os.environ)
    full_env["PYTHONPATH"] = str(SRC_ROOT) + os.pathsep + full_env.get("PYTHONPATH", "")
    for key in ("SERIAL_READ_RUN", "SERIAL_READ_SIBLING_WAIT_SEC"):
        full_env.pop(key, None)
    full_env["SERIAL_READ_SIBLING_WAIT_SEC"] = "0"
    # Pin N=4 to keep records short; the default is checked in TestJudge.
    full_env["SERIAL_READ_RUN"] = "4"
    if env:
        full_env.update(env)
    payload = {
        "hook_event_name": "PreToolUse", "transcript_path": str(path),
        "tool_use_id": tool_use_id, "tool_name": name, "tool_input": tool_input,
    }
    proc = subprocess.run(
        [sys.executable, str(srg.HOOK_SCRIPT)], input=json.dumps(payload, ensure_ascii=False),
        capture_output=True, text=True, env=full_env, timeout=15,
    )
    out = proc.stdout.strip()
    return (json.loads(out) if out else None), proc


class TestSerialReadGuardHook:
    def test_a_lookup_after_four_single_lookups_is_rejected(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_singles(4), _assistant("m4", ("t4", "Grep", {"pattern": "x"}))])
        result, proc = run_guard(path, "t4", "Grep", {"pattern": "x"})
        assert proc.returncode == 0
        assert result is not None
        out = result["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny"
        assert out["permissionDecisionReason"].startswith(srg.MARKER)
        assert "한 응답에 함께 불러라" in out["permissionDecisionReason"]
        assert "같은 호출을 그대로 다시 불러라" in out["permissionDecisionReason"]

    def test_rejects_even_if_the_current_line_is_not_yet_recorded(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_singles(4)])
        result, _ = run_guard(path, "t4", "Read", {"file_path": "/z"})
        assert result is not None

    def test_three_single_lookups_pass(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_singles(3), _assistant("m3", ("t3", "Read", {"file_path": "/z"}))])
        result, proc = run_guard(path, "t3", "Read", {"file_path": "/z"})
        assert proc.returncode == 0
        assert result is None

    def test_write_tools_are_not_blocked(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_singles(6)])
        result, _ = run_guard(path, "tx", "Edit", {"file_path": "/a"})
        assert result is None
        result, _ = run_guard(path, "tx", "Bash", {"command": "git push origin main"})
        assert result is None

    def test_calling_rejected_call_again_as_is_passes(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        records = [
            _human(), *_singles(4),
            _assistant("m4", ("t4", "Grep", {"pattern": "x"})), _result("t4", srg.REASON.format(run=4)),
            _assistant("m5", ("t5", "Grep", {"pattern": "x"})),
        ]
        _write(path, records)
        result, _ = run_guard(path, "t5", "Grep", {"pattern": "x"})
        assert result is None

    def test_a_hook_rejection_prefix_in_the_transcript_still_lets_the_recall_pass(self, tmp_path: Path) -> None:
        # claude 2.1.321 records a denial as "PreToolUse:<tool> hook error: <reason>".
        path = tmp_path / "t.jsonl"
        records = [
            _human(), *_singles(4),
            _assistant("m4", ("t4", "Grep", {"pattern": "x"})),
            _result("t4", "PreToolUse:Grep hook error: " + srg.REASON.format(run=4)),
            _assistant("m5", ("t5", "Grep", {"pattern": "x"})),
        ]
        _write(path, records)
        result, _ = run_guard(path, "t5", "Grep", {"pattern": "x"})
        assert result is None

    def test_counts_again_after_rejection(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        records = [
            _human(), *_singles(4),
            _assistant("m4", ("t4", "Grep", {"pattern": "x"})), _result("t4", srg.REASON.format(run=4)),
            _assistant("m5", ("t5", "Grep", {"pattern": "x"})), _result("t5"),
            *_singles(2, start=6),
        ]
        _write(path, records)
        # Three single calls after the denial (including the retry) still pass.
        result, _ = run_guard(path, "t9", "Read", {"file_path": "/q"})
        assert result is None
        _write(path, [*records, *_singles(1, start=8)])
        # The fourth one piling up denies again.
        result, _ = run_guard(path, "t10", "Read", {"file_path": "/q"})
        assert result is not None

    def test_passes_when_same_response_has_sibling_calls(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [
            _human(), *_singles(4),
            _assistant("m4", ("t4", "Read", {"file_path": "/a"})),
            _assistant("m4", ("t5", "Read", {"file_path": "/b"})),
        ])
        result, _ = run_guard(path, "t4", "Read", {"file_path": "/a"})
        assert result is None

    def test_passes_if_a_sibling_call_is_recorded_during_the_standby(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        records = [_human(), *_singles(4), _assistant("m4", ("t4", "Read", {"file_path": "/a"}))]
        _write(path, records)

        def late_sibling() -> None:
            time.sleep(0.4)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(_assistant("m4", ("t5", "Read", {"file_path": "/b"}))) + "\n")

        writer = threading.Thread(target=late_sibling)
        writer.start()
        result, _ = run_guard(path, "t4", "Read", {"file_path": "/a"}, {"SERIAL_READ_SIBLING_WAIT_SEC": "3"})
        writer.join()
        assert result is None

    def test_discards_counted_ones_if_new_request(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_singles(4), _human("다음 일"), *_singles(1, start=10)])
        result, _ = run_guard(path, "t11", "Read", {"file_path": "/z"})
        assert result is None

    def test_n_changed_via_env_and_0_turns_it_off(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_singles(4)])
        result, _ = run_guard(path, "t4", "Read", {"file_path": "/z"}, {"SERIAL_READ_RUN": "6"})
        assert result is None
        result, _ = run_guard(path, "t4", "Read", {"file_path": "/z"}, {"SERIAL_READ_RUN": "0"})
        assert result is None
        result, _ = run_guard(path, "t4", "Read", {"file_path": "/z"}, {"SERIAL_READ_RUN": "3"})
        assert result is not None

    def test_does_not_fail_even_without_a_transcript(self, tmp_path: Path) -> None:
        result, proc = run_guard(tmp_path / "없음.jsonl", "t1", "Read", {"file_path": "/a"})
        assert proc.returncode == 0
        assert result is None


class TestCallsMadeByAScript:
    def test_a_lookup_in_a_script_passes_after_a_script_of_many_lookups(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        given = {"command": "cat /r/a.rs | head -400"}
        _write(path, [_human(), *_ended_script("s1", 19), _running_script_call("s2", "s2-0", "Bash", given)])
        result, _ = run_guard(path, "s2-0", "Bash", given)
        assert result is None

    def test_a_lookup_in_a_script_passes_after_single_lookups(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_singles(4), _running_script_call("s1", "s1-0", "Read", {"file_path": "/z"})])
        result, _ = run_guard(path, "s1-0", "Read", {"file_path": "/z"})
        assert result is None

    def test_a_script_of_many_lookups_is_not_a_run_of_single_lookups(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_ended_script("s1", 19)])
        result, _ = run_guard(path, "t1", "Read", {"file_path": "/z"})
        assert result is None

    def test_single_lookups_after_a_script_are_still_rejected(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_ended_script("s1", 3), *_singles(4)])
        result, _ = run_guard(path, "t9", "Read", {"file_path": "/z"})
        assert result is not None


class TestJudge:
    def test_default_value_is_9_single_lookups(self) -> None:
        responses = [Response(f"c{i}", [Use(f"c{i}", "Read", {})]) for i in range(9)]
        assert srg.DEFAULT_RUN == 9
        assert srg.judge(responses[:8], "x", "Read", {}) == ("short_run", 8)
        assert srg.judge(responses, "x", "Read", {}) == ("deny", 9)

    def test_when_a_bundle_response_intervenes_it_is_cut(self) -> None:
        responses = [
            Response("a", [Use("1", "Read", {})]),
            Response("b", [Use("2", "Read", {}), Use("3", "Grep", {})]),
            *[Response(f"c{i}", [Use(f"c{i}", "Read", {})]) for i in range(3)],
        ]
        assert srg.judge(responses, "x", "Read", {}, 4) == ("short_run", 3)

    def test_call_bundling_several_lookups_in_one_bash_passes_and_breaks_the_streak(self) -> None:
        bundled = {"command": "cd /r; grep -n x a.py; sed -n 1,40p b.py"}
        singles = [Response(f"c{i}", [Use(f"c{i}", "Read", {})]) for i in range(6)]
        assert srg.judge(singles, "x", "Bash", bundled) == ("batched", 0)
        chain = [Response(f"b{i}", [Use(f"b{i}", "Bash", bundled)]) for i in range(7)]
        assert srg.judge(chain, "x", "Read", {}) == ("short_run", 0)

    def test_bash_with_only_pipe_and_cd_attached_counts_as_single_item(self) -> None:
        single = {"command": "cd /r && grep -rn x . 2>&1 | head -20"}
        responses = [Response(f"c{i}", [Use(f"c{i}", "Bash", single)]) for i in range(9)]
        assert srg.judge(responses, "x", "Bash", single) == ("deny", 9)

    def test_a_bash_with_only_a_preparation_command_appended_does_not_break_the_streak(self) -> None:
        padded = {"command": "[ -f a ] && cat a; pwd; cat a # x; y"}
        responses = [Response(f"c{i}", [Use(f"c{i}", "Bash", padded)]) for i in range(9)]
        assert srg.judge(responses, "x", "Bash", padded) == ("deny", 9)
        assert srg.judge(responses, "x", "Read", {}) == ("deny", 9)

    def test_without_tool_use_id_the_last_same_call_is_taken_as_itself(self) -> None:
        responses = [Response(f"c{i}", [Use(f"c{i}", "Read", {"p": i})]) for i in range(5)]
        assert srg.judge(responses, None, "Read", {"p": 4}, 4) == ("deny", 4)


def test_loaded_into_engine_config_as_guard_for_all_tools() -> None:
    from slack_cli_agent.guard.pretool import dispatch

    groups = guard_hook_settings()["hooks"]["PreToolUse"]
    assert [g["matcher"] for g in groups] == ["*"]
    assert groups[0]["hooks"][0]["command"].startswith(sys.executable)
    assert (srg.NAME, srg.__name__, False) in dispatch.ORDER
