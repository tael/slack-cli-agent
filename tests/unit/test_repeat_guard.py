"""Tests for guard/pretool/repeat_guard.py.

Like the serial_read_guard tests, it runs as a real subprocess to check the hook
protocol (stdin, exit 0, stdout JSON), and exercises the decision rules lightly by
calling judge() and similar() directly.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from slack_cli_agent.engine.guard_hooks import guard_hook_settings
from slack_cli_agent.guard.hookkit import Response, Use
from slack_cli_agent.guard.pretool import repeat_guard as rg

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"

CMD = "uv run python q.py --day 2026-11-07"


def _assistant(message_id: str, *uses: tuple[str, str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "id": message_id,
            "content": [{"type": "tool_use", "id": i, "name": n, "input": inp} for i, n, inp in uses],
        },
    }


def _result(tool_use_id: str, text: str = "ok", is_error: bool = False) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": tool_use_id, "content": text}
    if is_error:
        block["is_error"] = True
    return {"type": "user", "message": {"content": [block]}}


def _human(text: str = "조사해 줘") -> dict[str, Any]:
    return {"type": "user", "message": {"content": text}}


def _bash(n: int, command: str = CMD, start: int = 0, output: str | None = None) -> list[dict[str, Any]]:
    """n responses of the same command. Each fails with a different message
    unless ``output`` is given, which every call then returns."""
    records: list[dict[str, Any]] = []
    for i in range(start, start + n):
        result = _result(f"t{i}", output) if output is not None else _result(f"t{i}", f"Exit code 1 line {i}", True)
        records += [_assistant(f"m{i}", (f"t{i}", "Bash", {"command": command})), result]
    return records


def _write(path: Path, records: list[dict[str, Any]]) -> None:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")


def run_guard(
    path: Path, tool_use_id: str, name: str, tool_input: dict[str, Any], env: dict[str, str] | None = None,
) -> tuple[dict[str, Any] | None, subprocess.CompletedProcess[str]]:
    full_env = dict(os.environ)
    full_env["PYTHONPATH"] = str(SRC_ROOT) + os.pathsep + full_env.get("PYTHONPATH", "")
    for key in ("REPEAT_GUARD_RUN", "REPEAT_GUARD_SIMILARITY"):
        full_env.pop(key, None)
    if env:
        full_env.update(env)
    payload = {
        "hook_event_name": "PreToolUse", "transcript_path": str(path),
        "tool_use_id": tool_use_id, "tool_name": name, "tool_input": tool_input,
    }
    proc = subprocess.run(
        [sys.executable, str(rg.HOOK_SCRIPT)], input=json.dumps(payload, ensure_ascii=False),
        capture_output=True, text=True, env=full_env, timeout=15,
    )
    out = proc.stdout.strip()
    return (json.loads(out) if out else None), proc


def _denied(out: dict[str, Any] | None) -> bool:
    return bool(out) and out["hookSpecificOutput"]["permissionDecision"] == "deny"  # type: ignore[index]


class TestRepeatGuardHook:
    def test_fourth_after_same_call_three_times_is_rejected(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_bash(3), _assistant("m3", ("t3", "Bash", {"command": CMD}))])
        out, proc = run_guard(path, "t3", "Bash", {"command": CMD})
        assert proc.returncode == 0
        assert _denied(out)
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]  # type: ignore[index]
        assert reason.startswith(rg.MARKER)
        assert "3번" in reason
        assert "스크립트" in reason

    def test_rejects_even_if_the_current_line_is_not_yet_recorded(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_bash(3)])
        out, _ = run_guard(path, "t3", "Bash", {"command": CMD})
        assert _denied(out)

    def test_rejects_even_after_receiving_same_output_3_times(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_bash(3, output="running\n")])
        out, _ = run_guard(path, "t3", "Bash", {"command": CMD})
        assert _denied(out)

    def test_result_changing_every_time_is_seen_as_progress_and_passes(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        records = [_human()]
        for i in range(3):
            records += [_assistant(f"m{i}", (f"t{i}", "Bash", {"command": CMD})), _result(f"t{i}", f"rows {i}")]
        _write(path, records)
        out, _ = run_guard(path, "t3", "Bash", {"command": CMD})
        assert out is None

    def test_same_call_twice_passes(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_bash(2)])
        out, proc = run_guard(path, "t2", "Bash", {"command": CMD})
        assert proc.returncode == 0
        assert out is None

    def test_commands_differing_only_in_whitespace_and_description_count_as_same_call(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_bash(3)])
        spaced = {"command": "uv  run python q.py\n--day 2026-11-07", "description": "다시"}
        out, _ = run_guard(path, "t3", "Bash", spaced)
        assert _denied(out)

    def test_it_breaks_if_another_command_intervenes(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        records = [_human(), *_bash(2), _assistant("x", ("tx", "Bash", {"command": "cat q.py"})), _result("tx"),
                   *_bash(1, start=5)]
        _write(path, records)
        out, _ = run_guard(path, "t9", "Bash", {"command": CMD})
        assert out is None

    def test_calling_again_after_rejection_passes_and_counts_again(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        denied = rg.REASON.format(run=3)
        records = [_human(), *_bash(3),
                   _assistant("m3", ("t3", "Bash", {"command": CMD})), _result("t3", denied)]
        _write(path, records)
        out, _ = run_guard(path, "t4", "Bash", {"command": CMD})
        assert out is None
        records += _bash(3, start=4)
        _write(path, records)
        out, _ = run_guard(path, "t7", "Bash", {"command": CMD})
        assert _denied(out)

    def test_a_hook_rejection_prefix_in_the_transcript_still_counts_as_its_own_rejection(self, tmp_path: Path) -> None:
        # # claude 2.1.321 records a denial as "PreToolUse:<tool> hook error: <reason>".
        path = tmp_path / "t.jsonl"
        denied = "PreToolUse:Bash hook error: " + rg.REASON.format(run=3)
        records = [_human(), *_bash(3),
                   _assistant("m3", ("t3", "Bash", {"command": CMD})), _result("t3", denied, is_error=True)]
        _write(path, records)
        out, _ = run_guard(path, "t4", "Bash", {"command": CMD})
        assert out is None

    def test_a_rejection_by_another_guard_does_not_cut_off(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        records = [_human(), *_bash(2),
                   _assistant("m2", ("t2", "Bash", {"command": CMD})), _result("t2", "[연속 단건 조회] 묶어라", True)]
        _write(path, records)
        out, _ = run_guard(path, "t3", "Bash", {"command": CMD})
        assert _denied(out)

    def test_discards_counted_ones_if_new_request(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_bash(3), _human("다시 해 줘")])
        out, _ = run_guard(path, "t3", "Bash", {"command": CMD})
        assert out is None

    def test_n_changed_via_env_and_0_turns_it_off(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_bash(2)])
        out, _ = run_guard(path, "t2", "Bash", {"command": CMD}, env={"REPEAT_GUARD_RUN": "2"})
        assert _denied(out)
        _write(path, [_human(), *_bash(5)])
        out, _ = run_guard(path, "t5", "Bash", {"command": CMD}, env={"REPEAT_GUARD_RUN": "0"})
        assert out is None

    def test_similarity_of_1_counts_only_exactly_same_calls(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        _write(path, [_human(), *_bash(3)])
        near = {"command": CMD.replace("07", "08")}
        out, _ = run_guard(path, "t3", "Bash", near)
        assert _denied(out)
        out, _ = run_guard(path, "t3", "Bash", near, env={"REPEAT_GUARD_SIMILARITY": "1"})
        assert out is None

    def test_does_not_fail_even_without_a_transcript(self, tmp_path: Path) -> None:
        out, proc = run_guard(tmp_path / "없음.jsonl", "t0", "Bash", {"command": CMD})
        assert proc.returncode == 0
        assert out is None

    def test_judges_a_long_transcript_quickly(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        long_cmd = "python - <<'EOF'\n" + "print(1)\n" * 400 + "EOF"
        records = [_human()]
        for i in range(200):
            use = (f"a{i}", "Bash", {"command": long_cmd + str(i)})
            records += [_assistant(f"a{i}", use), _result(f"a{i}", "x" * 500)]
        _write(path, records)
        started = time.monotonic()
        run_guard(path, "z", "Bash", {"command": long_cmd})
        assert time.monotonic() - started < 5


class TestSimilar:
    def test_different_tools_are_different(self) -> None:
        assert not rg.similar("Bash", {"command": "ls"}, "Grep", {"command": "ls"})

    def test_another_file_is_different_even_if_the_paths_overlap_for_long(self) -> None:
        base = "/Users/example/Jobs/tasks/a-very-long-task-directory-name/"
        assert not rg.similar("Read", {"file_path": base + "run1.out"}, "Read", {"file_path": base + "runner.log"})

    def test_page_turning_is_not_repetition(self) -> None:
        a = {"file_path": "/a/very/long/path/to/some/file.py", "offset": 100, "limit": 50}
        b = {**a, "offset": 150}
        assert not rg.similar("Read", a, "Read", b)
        assert rg.similar("Read", a, "Read", dict(a))

    def test_judges_by_similarity_when_input_slightly_differs(self) -> None:
        sql = {"statement": "SELECT count(*) FROM orders WHERE created_at >= '2026-11-01' AND status = 'DONE'"}
        fixed = {"statement": sql["statement"].replace("DONE", "DONE2")}
        other = {"statement": "SELECT * FROM riders LIMIT 10"}
        assert rg.similar("q", sql, "q", fixed)
        assert not rg.similar("q", sql, "q", other)
        assert not rg.similar("q", sql, "q", fixed, threshold=1.0)

    def test_a_long_script_with_one_changed_spot_counts_as_the_same_call(self) -> None:
        body = "".join(f"print({i})\n" for i in range(800))
        a = {"command": f"python - <<'EOF'\n{body}EOF"}
        b = {"command": a["command"].replace("print(400)", "print(401)")}
        started = time.monotonic()
        assert rg.similar("Bash", a, "Bash", b)
        assert not rg.similar("Bash", a, "Bash", {"command": "python - <<'EOF'\nprint('x')\nEOF"})
        # The budget guards against a quadratic comparison, not against a slow
        # runner: a CI job that ran this in 0.60 s has nothing wrong with it,
        # while a blowup on 800 lines costs orders of magnitude more.
        assert time.monotonic() - started < 10.0


class TestJudge:
    def test_default_value_is_3_preceding_responses(self) -> None:
        assert rg.DEFAULT_RUN == 3
        responses = [Response(f"m{i}", [Use(f"t{i}", "Bash", {"command": CMD}, result="same")]) for i in range(3)]
        assert rg.judge(responses, "t3", "Bash", {"command": CMD}) == ("deny", 3)

    def test_the_same_call_inside_a_bundle_is_also_counted(self) -> None:
        responses = [
            Response(f"m{i}", [
                Use(f"t{i}", "Bash", {"command": CMD}, result="same"), Use(f"u{i}", "Read", {"file_path": "/x"}),
            ])
            for i in range(3)
        ]
        assert rg.judge(responses, "t3", "Bash", {"command": CMD})[0] == "deny"

    def test_different_result_means_progress(self) -> None:
        responses = [
            Response(f"m{i}", [Use(f"t{i}", "Bash", {"command": CMD}, result=f"page {i}")]) for i in range(3)
        ]
        assert rg.judge(responses, "t3", "Bash", {"command": CMD}) == ("progress", 3)

    def test_does_not_block_when_result_not_yet_available(self) -> None:
        responses = [Response(f"m{i}", [Use(f"t{i}", "Bash", {"command": CMD})]) for i in range(3)]
        assert rg.judge(responses, "t3", "Bash", {"command": CMD})[0] == "progress"

    def test_todowrite_not_blocked(self) -> None:
        todo = {"todos": [{"content": "a", "status": "in_progress"}]}
        responses = [Response(f"m{i}", [Use(f"t{i}", "TodoWrite", todo)]) for i in range(5)]
        assert rg.judge(responses, "t5", "TodoWrite", todo) == ("exempt", 0)

    def test_without_tool_use_id_the_last_same_call_is_taken_as_itself(self) -> None:
        responses = [Response(f"m{i}", [Use(f"t{i}", "Bash", {"command": CMD}, result="same")]) for i in range(4)]
        assert rg.judge(responses, None, "Bash", {"command": CMD}) == ("deny", 3)


def test_loaded_into_engine_config_as_guard_for_all_tools() -> None:
    from slack_cli_agent.guard.pretool import dispatch

    groups = guard_hook_settings()["hooks"]["PreToolUse"]
    assert [g["matcher"] for g in groups] == ["*"]
    assert all(h["command"].startswith(sys.executable) for h in groups[0]["hooks"])
    assert (rg.NAME, rg.__name__, False) in dispatch.ORDER
