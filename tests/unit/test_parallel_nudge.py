"""PostToolUse parallel_nudge: a run of single lookups gets a reminder."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hook_support import assistant_row, human_row, run_hook, tool_result_row

from slack_cli_agent.guard.posttool import parallel_nudge


class TestParallelNudge:
    def _payload(self, tmp_path: Path, records: list[dict[str, Any]]) -> dict[str, Any]:
        path = tmp_path / "transcript.jsonl"
        path.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8",
        )
        return {"hook_event_name": "PostToolUse", "transcript_path": str(path)}

    def _single_reads(self, n: int) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = [human_row()]
        for i in range(n):
            records += [assistant_row(f"m{i}", ("Read", {"file_path": f"/f{i}"})), tool_result_row()]
        return records

    def test_notifies_from_the_first_single_lookup(self, tmp_path: Path) -> None:
        result, proc = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, self._single_reads(1)))
        assert proc.returncode == 0
        assert result is not None
        out = result["hookSpecificOutput"]
        assert out["hookEventName"] == "PostToolUse"
        assert out["additionalContext"] == parallel_nudge.MESSAGE
        assert "permissionDecision" not in out

    def test_quiet_on_a_lookup_a_script_made(self, tmp_path: Path) -> None:
        call = {"type": "tool_use", "id": "a", "name": "Read", "input": {"file_path": "/z"}}
        records = [*self._single_reads(2), {"type": "host-row", "ranByToolUseId": "s1", "block": call}]
        payload = {**self._payload(tmp_path, records), "tool_use_id": "a"}
        result, _ = run_hook(parallel_nudge.HOOK_SCRIPT, payload)
        assert result is None

    def test_a_run_of_single_lookups_keeps_notifying(self, tmp_path: Path) -> None:
        result, proc = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, self._single_reads(3)))
        assert proc.returncode == 0
        assert result is not None
        assert result["hookSpecificOutput"]["additionalContext"] == parallel_nudge.MESSAGE

    def test_quiet_right_after_a_response_that_called_two_tools(self, tmp_path: Path) -> None:
        records = [
            *self._single_reads(2),
            assistant_row("mb", ("Read", {"file_path": "/a"}), ("Grep", {"pattern": "x"})), tool_result_row(),
        ]
        result, _ = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, records))
        assert result is None

    def test_counts_again_after_a_batched_response(self, tmp_path: Path) -> None:
        records = [
            *self._single_reads(2),
            assistant_row("mb", ("Read", {"file_path": "/a"}), ("Grep", {"pattern": "x"})), tool_result_row(),
            assistant_row("mc", ("Glob", {"pattern": "*"})), tool_result_row(),
        ]
        result, _ = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, records))
        assert result is not None

    def test_an_agent_result_gets_the_answer_now_reminder(self, tmp_path: Path) -> None:
        for tool in ("Agent", "Task"):
            records = [
                human_row(),
                assistant_row("ma", (tool, {"subagent_type": "lookup", "prompt": "a"})), tool_result_row(),
            ]
            result, _ = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, records))
            assert result is not None
            assert result["hookSpecificOutput"]["additionalContext"] == parallel_nudge.AGENT_MESSAGE

    def test_a_lookup_after_an_agent_result_keeps_the_batching_reminder(self, tmp_path: Path) -> None:
        records = [
            human_row(),
            assistant_row("ma", ("Agent", {"subagent_type": "lookup", "prompt": "a"})), tool_result_row(),
            assistant_row("mb", ("Read", {"file_path": "/a"})), tool_result_row(),
        ]
        result, _ = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, records))
        assert result is not None
        assert result["hookSpecificOutput"]["additionalContext"] == parallel_nudge.MESSAGE

    def test_a_lone_subagent_branch_counts_as_a_single_call(self, tmp_path: Path) -> None:
        records = [
            human_row(),
            assistant_row("ma", ("Agent", {"subagent_type": "lookup", "prompt": "a"})), tool_result_row(),
        ]
        result, _ = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, records))
        assert result is not None

    def test_quiet_after_two_subagent_branches_in_one_response(self, tmp_path: Path) -> None:
        records = [
            human_row(),
            assistant_row(
                "ma",
                ("Agent", {"subagent_type": "lookup", "prompt": "a"}),
                ("Agent", {"subagent_type": "probe", "prompt": "b"}),
            ),
            tool_result_row(),
        ]
        result, _ = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, records))
        assert result is None

    def test_discards_counted_ones_when_new_request_comes(self, tmp_path: Path) -> None:
        records = [
            *self._single_reads(2), human_row("다음 일"),
            assistant_row("n1", ("Read", {"file_path": "/x"})), tool_result_row(),
            assistant_row("n2", ("Read", {"file_path": "/y"}), ("Grep", {"pattern": "z"})), tool_result_row(),
        ]
        result, _ = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, records))
        assert result is None

    def test_counts_lookups_bundled_in_one_bash_line(self) -> None:
        count = parallel_nudge.bash_lookups
        assert count("cd /r; ls src; grep -n x a.py") == 2
        assert count("grep -rn x . 2>&1 | head -20") == 1
        assert count("echo ---; cat a && cat b || true") == 2
        assert count("rg 'a;b' src") == 1
        assert count("python3 - <<'EOF'\nimport os\nprint(1)\nprint(2)\nEOF") == 1
        assert count("X=1 cat a\nwc -l b") == 2
        assert parallel_nudge.is_bundled("Bash", {"command": "cat a; cat b"}) is True
        assert parallel_nudge.is_bundled("Read", {"file_path": "/a"}) is False

    def test_preparation_check_reserved_word_comment_and_duplicate_are_not_counted_as_lookups(self) -> None:
        count = parallel_nudge.bash_lookups
        assert count("cat f; pwd") == 1
        assert count("cat f; date") == 1
        assert count("cat f; cat f") == 1
        assert count("[ -f x ] && cat x") == 1
        assert count("test -d d && ls d") == 1
        assert count("if [ -f x ]; then cat x; fi") == 1
        assert count("{ cat f; }") == 1
        assert count("for f in a; do cat $f; done") == 1
        assert count("cat f # a; b") == 1
        assert count("# don't\ncat a\ncat b") == 2
        assert count("make 2>&1 |& grep x") == 1
        assert count("echo `ls; pwd`; cat a") == 1

    def test_when_a_bundled_bash_intervenes_it_does_not_notify(self, tmp_path: Path) -> None:
        records = [
            *self._single_reads(2),
            assistant_row("mb", ("Bash", {"command": "cat a; grep x b"})), tool_result_row(),
        ]
        result, _ = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, records))
        assert result is None

    def test_write_command_is_not_counted_as_lookup(self) -> None:
        assert parallel_nudge.is_read("Bash", {"command": "git push origin main"}) is False
        assert parallel_nudge.is_read("Bash", {"command": "rg foo src"}) is True
        assert parallel_nudge.is_read("mcp__slack__slack_search", {}) is True
        assert parallel_nudge.is_read("mcp__slack__slack_post_message", {}) is False
        assert parallel_nudge.is_read("Edit", {}) is False
        # serial_read_guard rejects on this judgment, so signals, copies, in-place edits and script writes must not
        # count as lookups.
        for command in (
            "kill -TERM 123", "cp a b", "sed -i '' s/a/b/ f", "echo x | tee out",
            "python3 - <<'EOF'\nopen(p, 'w').write(s)\nEOF",
        ):
            assert parallel_nudge.is_read("Bash", {"command": command}) is False, command
        assert parallel_nudge.is_read("Bash", {"command": "grep -n x f.py | head; git log -3"}) is True

    def test_listing_calls_count_as_lookup(self) -> None:
        for command in ("launchctl list | grep bot", "launchctl print gui/501/local.bot"):
            assert parallel_nudge.is_read("Bash", {"command": command}) is True, command
        for command in ("launchctl kickstart -k gui/501/local.bot", "launchctl bootout gui/501/local.bot"):
            assert parallel_nudge.is_read("Bash", {"command": command}) is False, command
        assert parallel_nudge.is_read("mcp__slack_readonly__slack_message_lookup", {}) is True

    def test_install_and_test_execution_do_not_count_as_lookup(self) -> None:
        # A virtualenv pip install was counted as consecutive single lookups and rejected.
        for command in (
            "cd /w; .venv-cad/bin/python -m pip install -q matplotlib 2>&1 | tail -3",
            "pip install foo", "pip3 install foo", "uv pip install --python .venv/bin/python x",
            "uv sync", "python3 -m venv env", "npm ci", "brew install jq",
            ".venv/bin/python -m pytest -q tests/unit", "pytest -x",
            "git worktree add -b b /tmp/w HEAD",
        ):
            assert parallel_nudge.is_read("Bash", {"command": command}) is False, command
        for command in ("pip show foo", "pip list | head", "uv pip list", "rg pytest src"):
            assert parallel_nudge.is_read("Bash", {"command": command}) is True, command

    def test_logs_one_line_per_reminder_with_the_next_response_width(self, tmp_path: Path) -> None:
        state = tmp_path / "state"
        env = {"SCA_STATE_DIR": str(state)}
        first = [
            human_row("[이 대화의 위치 : channel=C0EXAMPLE03 thread_ts=1.1] 조사해 줘"),
            assistant_row("m0", ("Read", {"file_path": "/f0"})), tool_result_row(),
        ]
        result, _ = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, first), env)
        assert result is not None
        log = state / parallel_nudge.NUDGE_LOG_FILE
        assert (state / parallel_nudge.NUDGE_PENDING_FILE).exists()
        assert not log.exists()  # held back until the next response is countable

        batched = [
            *first,
            assistant_row("m1", ("Read", {"file_path": "/a"}), ("Grep", {"pattern": "x"})), tool_result_row(),
        ]
        run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, batched), env)
        lines = log.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["channel"] == "C0EXAMPLE03"
        assert record["trigger_tool"] == "Read"
        assert "/f0" in record["trigger_input"]
        assert record["next_uses"] == 2
        assert record["run"] == 1
        assert record["time"]
        assert not (state / parallel_nudge.NUDGE_PENDING_FILE).exists()

    def test_without_a_state_dir_it_still_notifies(self, tmp_path: Path) -> None:
        result, proc = run_hook(
            parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, self._single_reads(1)), {"SCA_STATE_DIR": ""},
        )
        assert proc.returncode == 0
        assert result is not None

    def test_does_not_fail_even_without_a_transcript(self, tmp_path: Path) -> None:
        result, proc = run_hook(
            parallel_nudge.HOOK_SCRIPT, {"transcript_path": str(tmp_path / "없음.jsonl")},
        )
        assert proc.returncode == 0
        assert result is None
