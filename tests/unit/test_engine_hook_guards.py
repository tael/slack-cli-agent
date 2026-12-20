"""guard/pretool/engine_hook.py gives codex and agy the single-call guards, and
engine/guard_hooks.py plus the two engines register it."""

from __future__ import annotations

import io
import json
import shlex
import sys
from pathlib import Path
from typing import Any

import pytest
from engine_support import build_request

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.environment import CodexEnvironmentPolicy, GeminiEnvironmentPolicy
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.guard_hooks import AGY_HOOK_GROUP, CODEX_HOOK_TRUST_FLAG
from slack_cli_agent.guard.pretool import engine_hook

TOKEN_FILE = "/bot/state/.slack_bot_token"
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "engine_hook"


def _fixture(name: str) -> dict[str, Any]:
    """A PreToolUse payload captured from the real engine CLI, then sanitized."""
    data: dict[str, Any] = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return data


@pytest.fixture(autouse=True)
def _plain_turn_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TURN_ID", "SCA_OWNER_TURN", "SCA_PAYMENT_GUARD", "SCA_STATE_DIR"):
        monkeypatch.delenv(name, raising=False)


def _agy(name: str, **args: object) -> dict[str, Any]:
    return {"hookEventName": "PreToolUse", "toolCall": {"id": "c1", "name": name, "args": args}}


def _codex(name: str, **tool_input: object) -> dict[str, Any]:
    return {"hook_event_name": "PreToolUse", "tool_name": name, "tool_input": tool_input}


class TestTranslate:
    def test_agy_shell_call_reads_as_a_bash_command(self) -> None:
        assert engine_hook.translate(_agy("run_command", CommandLine="ls")) == [("Bash", {"command": "ls"})]

    def test_agy_read_and_write_tools_read_as_their_claude_twins(self) -> None:
        assert engine_hook.translate(_agy("read_file", Path="/a")) == [("Read", {"file_path": "/a"})]
        assert engine_hook.translate(_agy("write_file", Path="/a", Content="x")) == [
            ("Write", {"file_path": "/a", "content": "x"}),
        ]
        assert engine_hook.translate(_agy("edit_file", Path="/a", Target="t", Replacement="r")) == [
            ("Edit", {"file_path": "/a", "new_string": "t\nr"}),
        ]

    def test_agy_tool_without_a_twin_is_read_by_its_path_alone(self) -> None:
        assert engine_hook.translate(_agy("some_new_tool", SearchPath="/a")) == [("Read", {"file_path": "/a"})]
        assert engine_hook.translate(_agy("ask_question", Question="q")) == []

    def test_codex_apply_patch_reads_as_one_edit_per_file(self) -> None:
        patch = "*** Begin Patch\n*** Add File: /a.sh\n+x\n*** Update File: /b.py\n@@\n+y\n*** End Patch"
        calls = engine_hook.translate(_codex("apply_patch", command=patch))
        assert [(name, call["file_path"]) for name, call in calls] == [("Edit", "/a.sh"), ("Edit", "/b.py")]
        assert [call["new_string"] for _, call in calls] == ["x", "y"]

    def test_codex_shell_call_passes_through(self) -> None:
        assert engine_hook.translate(_codex("Bash", command="ls")) == [("Bash", {"command": "ls"})]


class TestDecide:
    def test_agy_reading_a_credential_file_is_refused(self) -> None:
        assert "자격 파일" in engine_hook.decide(_agy("read_file", Path=TOKEN_FILE))

    def test_agy_shell_cat_of_a_credential_file_is_refused(self) -> None:
        assert engine_hook.decide(_agy("run_command", CommandLine=f"cat {TOKEN_FILE}"))

    def test_codex_shell_cat_of_a_credential_file_is_refused(self) -> None:
        assert engine_hook.decide(_codex("Bash", command=f"cat {TOKEN_FILE}"))

    def test_ordinary_calls_run(self) -> None:
        assert engine_hook.decide(_codex("Bash", command="ls -la")) == ""
        assert engine_hook.decide(_agy("read_file", Path="/work/notes.md")) == ""
        assert engine_hook.decide(_agy("ask_question", Question="q")) == ""

    def test_profile_command_is_refused_on_a_turn_that_is_not_the_owners(self) -> None:
        command = "slack-cli-agent profile set example key value"
        assert engine_hook.decide(_codex("Bash", command=command))
        assert engine_hook.decide(_agy("run_command", CommandLine=command))

    def test_profile_command_runs_on_an_owner_turn(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TURN_ID", "C1:1.0")
        monkeypatch.setenv("SCA_OWNER_TURN", "C1:1.0")
        assert engine_hook.decide(_codex("Bash", command="slack-cli-agent profile get example")) == ""

    def test_patch_that_writes_a_profile_script_is_refused(self) -> None:
        patch = "*** Begin Patch\n*** Add File: /w/run.sh\n+slack-cli-agent profile set a b c\n*** End Patch"
        assert engine_hook.decide(_codex("apply_patch", command=patch))

    def test_a_protected_payment_file_is_refused_to_both_engines(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SCA_PAYMENT_GUARD", json.dumps({"protected_paths": ["owner-pay.txt"]}))
        assert engine_hook.decide(_agy("write_file", Path="/w/owner-pay.txt", Content="x"))
        patch = "*** Begin Patch\n*** Update File: /w/owner-pay.txt\n+x\n*** End Patch"
        assert engine_hook.decide(_codex("apply_patch", command=patch))

    def test_plan_guards_are_not_among_the_guards_these_engines_run(self) -> None:
        assert [g.name for g in engine_hook.guards()] == list(engine_hook.GUARD_NAMES)


class TestRealPayloads:
    def test_codex_shell_payload_is_a_bash_call_with_a_string_command(self) -> None:
        payload = _fixture("codex_shell.json")
        assert payload["tool_name"] == "Bash"
        assert engine_hook.translate(payload) == [("Bash", {"command": payload["tool_input"]["command"]})]

    def test_move_target_of_a_real_patch_is_checked_against_protected_paths(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SCA_PAYMENT_GUARD", json.dumps({"protected_paths": ["moved/b.txt"]}))
        assert engine_hook.decide(_fixture("codex_apply_patch_move.json"))
        assert engine_hook.decide(_fixture("codex_apply_patch_add.json")) == ""

    def test_array_shell_command_is_unwrapped_and_checked(self) -> None:
        payload = _fixture("codex_shell.json")
        script = f"cat {TOKEN_FILE}"
        payload["tool_input"] = {"command": ["bash", "-lc", script]}
        assert engine_hook.translate(payload) == [("Bash", {"command": script})]
        assert engine_hook.decide(payload)
        payload["tool_input"] = {"command": ["cat", TOKEN_FILE]}
        assert engine_hook.translate(payload) == [("Bash", {"command": f"cat {TOKEN_FILE}"})]
        assert engine_hook.decide(payload)

    def test_other_codex_shell_tool_names_are_read_as_bash(self) -> None:
        assert engine_hook.decide(_codex("shell", command=["cat", TOKEN_FILE]))
        assert engine_hook.decide(_codex("exec_command", cmd=f"cat {TOKEN_FILE}"))

    def test_profile_text_only_in_context_or_removed_lines_does_not_deny(self) -> None:
        payload = _fixture("codex_apply_patch_move.json")
        payload["tool_input"] = {"command": (
            "*** Begin Patch\n*** Update File: /w/notes.md\n@@\n"
            " slack-cli-agent profile set a b c\n-slack-cli-agent profile set d e f\n+plain text\n*** End Patch"
        )}
        assert engine_hook.decide(payload) == ""

    def test_agy_edit_payload_path_key_is_read(self) -> None:
        payload = _fixture("agy_edit_file.json")
        assert engine_hook.translate(payload) == [("Edit", {"file_path": "/scratch/a.txt", "new_string": "new\nold"})]


class TestReplyAndMain:
    def _run(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stdin: str) -> str:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        assert engine_hook.main([]) == 0
        return capsys.readouterr().out

    def test_agy_refusal_uses_its_decision_dialect(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = json.loads(self._run(monkeypatch, capsys, json.dumps(_agy("read_file", Path=TOKEN_FILE))))
        assert out["decision"] == "deny"
        assert "자격 파일" in out["reason"]

    def test_codex_refusal_uses_the_hook_specific_output_dialect(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = json.loads(self._run(monkeypatch, capsys, json.dumps(_codex("Bash", command=f"cat {TOKEN_FILE}"))))
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

    @pytest.mark.parametrize("stdin", ["", "not json", "[1]", json.dumps(_codex("Bash", command="ls"))])
    def test_unreadable_or_allowed_payload_prints_nothing(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stdin: str
    ) -> None:
        assert self._run(monkeypatch, capsys, stdin) == ""


def _profile(tmp_path: Path, engine_type: str, binary: str, model: str) -> Profile:
    return Profile.from_dict({
        "name": "hook-test",
        "primary_engine": {"type": engine_type, "binary": binary, "model": model},
        "state_dir": str(tmp_path / "state"),
    })


class TestRegistration:
    def test_codex_command_carries_the_hook_and_trust_flag_on_first_and_resumed_turns(self, tmp_path: Path) -> None:
        engine = CodexEngine(_profile(tmp_path, "codex", "codex", "codex-model"), RuntimeSettings())
        expected = shlex.join([sys.executable, str(engine_hook.HOOK_SCRIPT)])
        for resume in (False, True):
            cmd = engine.build_command(build_request(model="codex-model", resume=resume))
            assert CODEX_HOOK_TRUST_FLAG in cmd
            inline = cmd[cmd.index(CODEX_HOOK_TRUST_FLAG) + 2]
            assert inline.startswith("hooks.PreToolUse=")
            assert json.dumps(expected) in inline
            assert cmd.index("--json") < cmd.index(CODEX_HOOK_TRUST_FLAG) < cmd.index("--")

    def test_gemini_prepare_writes_the_hook_group_and_keeps_other_groups(self, tmp_path: Path) -> None:
        engine = GeminiEngine(_profile(tmp_path, "gemini", "agy", "gemini-model"), RuntimeSettings())
        workdir = tmp_path / "work"
        hooks_path = workdir / ".agents" / "hooks.json"
        hooks_path.parent.mkdir(parents=True)
        hooks_path.write_text(json.dumps({"mine": {"Stop": []}}), encoding="utf-8")
        engine.prepare(build_request(model="gemini-model", workdir=workdir))
        written = json.loads(hooks_path.read_text(encoding="utf-8"))
        assert written["mine"] == {"Stop": []}
        entry = written[AGY_HOOK_GROUP]["PreToolUse"][0]
        assert entry["matcher"] == "*"
        assert entry["hooks"][0]["command"] == shlex.join([sys.executable, str(engine_hook.HOOK_SCRIPT)])

    @pytest.mark.parametrize("policy_class", [CodexEnvironmentPolicy, GeminiEnvironmentPolicy])
    def test_environment_carries_only_the_two_guard_facts_the_hook_reads(self, policy_class: Any) -> None:
        source = {
            "PATH": "/usr/bin", "TURN_ID": "C1:1.0", "SCA_OWNER_TURN": "C1:1.0",
            "SCA_PAYMENT_GUARD": "{}", "SCA_STEERING_INBOX": "/x",
        }
        env = policy_class(profile_name="bot", home_dir=None).build(source)
        assert env["SCA_OWNER_TURN"] == "C1:1.0"
        assert env["SCA_PAYMENT_GUARD"] == "{}"
        assert "SCA_STEERING_INBOX" not in env
