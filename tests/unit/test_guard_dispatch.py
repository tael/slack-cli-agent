"""guard/pretool/dispatch: every PreToolUse guard in one hook process."""

from __future__ import annotations

import ast
import importlib
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.engine.guard_hooks import guard_hook_settings
from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import dispatch, scan_guard

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
SYSTEM_PYTHON = Path("/usr/bin/python3")

EXPECTED_ORDER = [
    "main_direct_guard",
    "turn_budget", "agent_cap", "restart_guard", "profile_edit_guard", "payment_secret_guard", "credential_read_guard",
    "install_guard", "scan_guard",
    "sleep_poll_guard", "long_run_guard",
    "wide_grep_guard", "wrapper_bypass_guard",
    "grep_syntax_guard", "commit_bypass_guard", "serial_read_guard", "vault_write_guard",
    "agent_schema_guard", "brief_guard",
    "plan_steps",
    "repeat_guard", "browser_route_guard", "vendor_path_guard", "glob_nomatch_guard", "fetch_blocked_domain_guard",
    "fetch_repeat_guard", "worker_wait_cap", "circuit_guard",
]
BASH_ONLY = {"restart_guard", "glob_nomatch_guard"} | set(EXPECTED_ORDER[7:13])

RESTART = {"tool_name": "Bash", "session_id": "s1", "tool_input": {"command": "launchctl kickstart -k gui/501/x"}}


def test_every_deny_carries_a_rule_id() -> None:
    missing = []
    for path in sorted((SRC_ROOT / "slack_cli_agent" / "guard").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not ast.unparse(node.func).endswith("GuardResult"):
                continue
            names = {keyword.arg for keyword in node.keywords}
            if "deny" in names and "rule_id" not in names:
                missing.append(f"{path.name}:{node.lineno}")
    assert missing == []


class TestSettings:
    def test_pretooluse_is_one_dispatcher_for_all_tools(self) -> None:
        groups = guard_hook_settings()["hooks"]["PreToolUse"]
        assert len(groups) == 1
        assert groups[0]["matcher"] == "*"
        assert [h["command"] for h in groups[0]["hooks"]] == [
            shlex.join([sys.executable, str(dispatch.HOOK_SCRIPT)]),
        ]

    def test_other_hook_items_stay_as_they_are(self) -> None:
        hooks = guard_hook_settings()["hooks"]
        assert sorted(hooks) == ["PostToolUse", "PostToolUseFailure", "PreToolUse", "Stop", "UserPromptSubmit"]
        assert "parallel_nudge.py" in hooks["PostToolUse"][0]["hooks"][0]["command"]
        assert "finish_hook.py" in hooks["Stop"][0]["hooks"][0]["command"]
        assert "prompt_start.py" in hooks["UserPromptSubmit"][0]["hooks"][0]["command"]

    def test_guard_order_equals_the_declaration(self) -> None:
        assert [name for name, _, _ in dispatch.ORDER] == EXPECTED_ORDER
        assert [g.name for g in dispatch.guards()] == EXPECTED_ORDER
        assert {name for name, _, bash_only in dispatch.ORDER if bash_only} == BASH_ONLY

    @pytest.mark.parametrize(("name", "module"), [(n, m) for n, m, _ in dispatch.ORDER])
    def test_each_guard_has_a_check_of_the_same_name(self, name: str, module: str) -> None:
        loaded = importlib.import_module(module)
        assert name == loaded.NAME
        assert callable(loaded.check)


def _guard(name: str, result: hookkit.GuardResult | None, seen: list[str], bash_only: bool = False) -> hookkit.Guard:
    def check(call: hookkit.Call) -> hookkit.GuardResult | None:
        seen.append(name)
        return result

    return hookkit.Guard(name, check, bash_only)


def _boom(seen: list[str]) -> hookkit.Guard:
    def check(call: hookkit.Call) -> hookkit.GuardResult | None:
        seen.append("boom")
        raise RuntimeError("깨짐")

    return hookkit.Guard("boom", check)


def _log_lines(state: Path) -> list[dict[str, Any]]:
    path = state / hookkit.GUARD_LOG_FILE
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _call(state: Path, tool: str = "Bash", **tool_input: Any) -> hookkit.Call:
    data = {"tool_name": tool, "session_id": "s1", "tool_input": tool_input}
    return hookkit.Call(data, {hookkit.STATE_DIR_ENV: str(state)})


LOG_FIELDS = {"time", "session", "guard", "tool", "decision", "reason"}


class TestReasonMasking:
    TOKEN = "xoxb-" + "0123456789-abcdefgh"

    @pytest.mark.parametrize(
        "result",
        [
            hookkit.GuardResult(deny=f"거부 {TOKEN}"),
            hookkit.GuardResult(context=f"보정 {TOKEN}", updated_input={"command": "ls"}),
            hookkit.GuardResult(context=f"안내 {TOKEN}"),
        ],
        ids=["deny", "rewrite", "context"],
    )
    def test_logged_reason_has_no_token(self, tmp_path: Path, result: hookkit.GuardResult) -> None:
        hookkit.run_guards([_guard("g", result, [])], _call(tmp_path, command="ls"))
        assert self.TOKEN not in (tmp_path / hookkit.GUARD_LOG_FILE).read_text(encoding="utf-8")

    def test_token_across_the_length_limit_leaves_no_fragment(self, tmp_path: Path) -> None:
        reason = "가" * (hookkit.LOG_REASON_CHARS - 8) + self.TOKEN
        hookkit.run_guards([_guard("g", hookkit.GuardResult(deny=reason), [])], _call(tmp_path, command="ls"))
        assert "xoxb-" not in _log_lines(tmp_path)[0]["reason"]


class TestRunGuards:
    def test_bash_only_guard_does_not_run_on_other_tools(self, tmp_path: Path) -> None:
        seen: list[str] = []
        guards = [_guard("b", hookkit.GuardResult(deny="막음"), seen, bash_only=True), _guard("a", None, seen)]
        assert hookkit.run_guards(guards, _call(tmp_path, "Read", file_path="/x")) is None
        assert seen == ["a"]

    def test_stops_at_first_rejection_and_later_guards_do_not_run(self, tmp_path: Path) -> None:
        seen: list[str] = []
        guards = [
            _guard("a", None, seen),
            _guard("b", hookkit.GuardResult(deny="첫 거부"), seen),
            _guard("c", hookkit.GuardResult(deny="둘째 거부"), seen),
        ]
        reply = hookkit.run_guards(guards, _call(tmp_path, command="ls"))
        assert seen == ["a", "b"]
        assert reply == {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "첫 거부\n[가드: b]",
        }}
        assert [(x["guard"], x["decision"], x["reason"]) for x in _log_lines(tmp_path)] == [("b", "deny", "첫 거부")]

    def test_guard_that_raised_exception_is_skipped_and_recorded(self, tmp_path: Path) -> None:
        seen: list[str] = []
        guards = [_boom(seen), _guard("b", hookkit.GuardResult(deny="거부"), seen)]
        reply = hookkit.run_guards(guards, _call(tmp_path, command="ls"))
        assert seen == ["boom", "b"]
        assert reply is not None and reply["hookSpecificOutput"]["permissionDecision"] == "deny"
        lines = _log_lines(tmp_path)
        assert [(x["guard"], x["decision"]) for x in lines] == [("boom", "error"), ("b", "deny")]
        assert "RuntimeError" in lines[0]["reason"]

    def test_passes_through_if_only_exception_occurs(self, tmp_path: Path) -> None:
        assert hookkit.run_guards([_boom([])], _call(tmp_path, command="ls")) is None

    def test_also_skips_guard_that_failed_to_load(self, tmp_path: Path) -> None:
        guards = [hookkit.Guard("없음", dispatch._lazy("slack_cli_agent.guard.pretool.없는_가드"))]
        assert hookkit.run_guards(guards, _call(tmp_path, command="ls")) is None
        assert _log_lines(tmp_path)[0]["decision"] == "error"

    def test_one_record_line_has_same_fields_per_guard(self, tmp_path: Path) -> None:
        seen: list[str] = []
        guards = [
            _boom(seen),
            _guard("ctx", hookkit.GuardResult(context="계획"), seen),
            _guard("no", hookkit.GuardResult(deny="거부"), seen),
        ]
        hookkit.run_guards(guards, _call(tmp_path, command="ls"))
        lines = _log_lines(tmp_path)
        assert [x["decision"] for x in lines] == ["error", "context", "deny"]
        for line in lines:
            extra = {"input_summary", "input_sha"} if line["decision"] == "deny" else set()
            assert set(line) == LOG_FIELDS | extra
            assert line["session"] == "s1" and line["tool"] == "Bash"

    def test_does_not_record_if_no_state_directory(self, tmp_path: Path) -> None:
        call = hookkit.Call({"tool_name": "Bash", "tool_input": {}}, {})
        reply = hookkit.run_guards([_guard("b", hookkit.GuardResult(deny="거부"), [])], call)
        assert reply is not None
        assert list(tmp_path.iterdir()) == []

    def test_injected_context_still_goes_along_when_a_later_guard_rejects(self, tmp_path: Path) -> None:
        seen: list[str] = []
        guards = [
            _guard("plan", hookkit.GuardResult(context="[작업 순서] 계획"), seen),
            _guard("no", hookkit.GuardResult(deny="거부"), seen),
        ]
        out = hookkit.run_guards(guards, _call(tmp_path, "Read", file_path="/x"))
        assert out is not None
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert out["hookSpecificOutput"]["additionalContext"] == "[작업 순서] 계획"

    def test_a_rewrite_is_discarded_when_rejected(self, tmp_path: Path) -> None:
        guards = [
            _guard("scan", hookkit.GuardResult(context="뺐다", updated_input={"command": "find -prune"}), []),
            _guard("no", hookkit.GuardResult(deny="거부"), []),
        ]
        out = hookkit.run_guards(guards, _call(tmp_path, command="find /"))
        assert out is not None
        assert "updatedInput" not in out["hookSpecificOutput"]
        assert "additionalContext" not in out["hookSpecificOutput"]

    def test_without_rejection_merges_rewrite_and_context(self, tmp_path: Path) -> None:
        guards = [
            _guard("scan", hookkit.GuardResult(context="뺐다", updated_input={"command": "find -prune"}), []),
            _guard("plan", hookkit.GuardResult(context="계획"), []),
        ]
        assert hookkit.run_guards(guards, _call(tmp_path, command="find /")) == {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": {"command": "find -prune"},
            "additionalContext": "뺐다\n\n계획",
        }}

    def test_rewrites_of_different_keys_are_both_kept(self, tmp_path: Path) -> None:
        guards = [
            _guard("glob", hookkit.GuardResult(updated_input={"command": "바뀜", "timeout": 9}), []),
            _guard("cap", hookkit.GuardResult(updated_input={"command": "원래", "timeout": 3}), []),
        ]
        out = hookkit.run_guards(guards, _call(tmp_path, command="원래", timeout=9))
        assert out is not None
        assert out["hookSpecificOutput"]["updatedInput"] == {"command": "바뀜", "timeout": 3}

    def test_a_later_rewrite_of_the_same_key_is_applied_on_the_earlier_one(self, tmp_path: Path) -> None:
        def add(word: str) -> hookkit.Guard:
            def check(call: hookkit.Call) -> hookkit.GuardResult | None:
                command = f"{call.tool_input['command']} {word}"
                return hookkit.GuardResult(context=word, updated_input={**call.tool_input, "command": command})

            return hookkit.Guard(word, check)

        out = hookkit.run_guards([add("하나"), add("둘")], _call(tmp_path, command="원래"))
        assert out is not None
        assert out["hookSpecificOutput"]["updatedInput"] == {"command": "원래 하나 둘"}
        assert out["hookSpecificOutput"]["additionalContext"] == "하나\n\n둘"

    def test_a_later_rewrite_that_no_longer_applies_leaves_no_context(self, tmp_path: Path) -> None:
        def quote(call: hookkit.Call) -> hookkit.GuardResult | None:
            if call.tool_input["command"] != "원래":
                return None
            return hookkit.GuardResult(context="보정", updated_input={"command": "원래 보정"})

        guards = [
            _guard("scan", hookkit.GuardResult(context="뺐다", updated_input={"command": "바뀜"}), []),
            hookkit.Guard("quote", quote),
        ]
        out = hookkit.run_guards(guards, _call(tmp_path, command="원래"))
        assert out is not None
        assert out["hookSpecificOutput"]["updatedInput"] == {"command": "바뀜"}
        assert out["hookSpecificOutput"]["additionalContext"] == "뺐다"

    def test_a_later_guard_sees_the_original_input(self, tmp_path: Path) -> None:
        inputs: list[Any] = []

        def look(call: hookkit.Call) -> hookkit.GuardResult | None:
            inputs.append(call.tool_input)
            return None

        guards = [
            _guard("scan", hookkit.GuardResult(updated_input={"command": "바뀜"}), []),
            hookkit.Guard("look", look),
        ]
        hookkit.run_guards(guards, _call(tmp_path, command="원래"))
        assert inputs == [{"command": "원래"}]


class TestCallRecords:
    def test_reads_once_and_splits_the_write_and_rereads_when_fresh(self, tmp_path: Path) -> None:
        transcript = tmp_path / "s.jsonl"
        transcript.write_text(json.dumps({"type": "user", "n": 1}) + "\n")
        call = hookkit.Call({"transcript_path": str(transcript)}, {})
        first = call.records()
        transcript.write_text(transcript.read_text() + json.dumps({"type": "user", "n": 2}) + "\n")
        assert call.records() is first and len(first) == 1
        assert len(call.records(fresh=True)) == 2
        assert len(call.records()) == 2


class TestDispatchGuards:
    def test_a_teammate_call_gets_the_same_guards_as_the_main(self, tmp_path: Path) -> None:
        """A teammate call carries agent_id; the all-tools guards still deny it."""
        path = str(tmp_path / "node_modules" / "x" / "perm-test.txt")
        data = {"tool_name": "Write", "tool_input": {"file_path": path, "content": "PERM"}, "agent_id": "awriter-1"}
        call = hookkit.Call(data, {hookkit.STATE_DIR_ENV: str(tmp_path)})
        out = hookkit.run_guards(dispatch.guards(), call)
        assert out is not None
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert [(x["guard"], x["decision"]) for x in _log_lines(tmp_path)] == [("vendor_path_guard", "deny")]

@pytest.mark.parametrize(
    ("command", "kept"),
    [
        (f"find {scan_guard.HOME} -type f; echo *.txt", ["-prune", "setopt nonomatch"]),
        (
            f"find {scan_guard.HOME} -type f; f() {{ echo; }}; f",
            ["-prune", "unalias f"],
        ),
    ],
    ids=["glob", "function"],
)
def test_two_command_rewrites_are_both_in_the_final_command(tmp_path: Path, command: str, kept: list[str]) -> None:
    out = hookkit.run_guards(dispatch.guards(), _call(tmp_path, command=command))
    assert out is not None
    hook = out["hookSpecificOutput"]
    for part in kept:
        assert part in hook["updatedInput"]["command"]
    assert "자동으로 뺐다" in hook["additionalContext"]


def test_the_command_wrapper_runs_after_the_vendor_grep_rewrite(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "node_modules" / "x").mkdir(parents=True)
    command = f"f() {{ echo; }}; grep -r needle {repo}"
    out = hookkit.run_guards(dispatch.guards(), _call(tmp_path, command=command))
    assert out is not None
    rewritten = out["hookSpecificOutput"]["updatedInput"]["command"]
    assert "unalias f" in rewritten and "--exclude-dir" in rewritten


def _run(python: str, payload: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/usr/bin/env", "-i", python, str(dispatch.HOOK_SCRIPT)],
        input=payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False),
        capture_output=True, text=True, timeout=30,
    )


PYTHONS = [
    pytest.param(sys.executable, id="venv"),
    pytest.param(
        str(SYSTEM_PYTHON), id="system",
        marks=pytest.mark.skipif(not SYSTEM_PYTHON.exists(), reason="/usr/bin/python3 가 없다"),
    ),
]


@pytest.mark.parametrize("python", PYTHONS)
class TestScript:
    def test_produces_rejection_even_in_empty_environment(self, python: str) -> None:
        proc = _run(python, RESTART)
        assert proc.returncode == 0, proc.stderr
        hook = json.loads(proc.stdout)["hookSpecificOutput"]
        assert hook["permissionDecision"] == "deny"
        assert hook["permissionDecisionReason"].endswith("[가드: restart_guard]")

    def test_emits_nothing_when_nothing_matches(self, python: str) -> None:
        proc = _run(python, {"tool_name": "Read", "tool_input": {"file_path": "/tmp/x"}})
        assert (proc.returncode, proc.stdout) == (0, "")

    def test_does_not_fail_on_broken_input(self, python: str) -> None:
        proc = _run(python, "not json")
        assert (proc.returncode, proc.stdout) == (0, "")


def test_the_standalone_execution_guard_also_answers_in_the_same_shape(tmp_path: Path) -> None:
    from slack_cli_agent.guard.pretool import restart_guard

    proc = subprocess.run(
        [sys.executable, str(restart_guard.HOOK_SCRIPT)], input=json.dumps(RESTART),
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "PYTHONPATH": str(SRC_ROOT), hookkit.STATE_DIR_ENV: str(tmp_path)},
    )
    hook = json.loads(proc.stdout)["hookSpecificOutput"]
    assert hook["permissionDecisionReason"].endswith("[가드: restart_guard]")
    assert [(x["guard"], x["decision"]) for x in _log_lines(tmp_path)] == [("restart_guard", "deny")]
