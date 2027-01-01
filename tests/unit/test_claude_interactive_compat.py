"""Golden tests: with interactive_session absent or False, the claude path is unchanged."""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path
from typing import Any

from engine_support import named
from test_engine import SETTINGS, claude_profile, profile_with, request

import slack_cli_agent
from slack_cli_agent.engine import dm_session as dm_session_module
from slack_cli_agent.engine.base import ElapsedSource, EngineRequest, Usage
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy

PACKAGE_DIR = str(Path(slack_cli_agent.__file__).parent)

GOLDEN_ARGV_HEAD = [
    "claude", "-p", "--output-format", "json", "--setting-sources", "", "--permission-mode", "dontAsk",
    "--model", "claude-sonnet-5", "--effort", "medium", "--allowedTools", "Read,Grep", "--tools", "Read,Grep",
    "--disallowedTools", "mcp__*", "--add-dir", "/tmp/a", "--add-dir", "/tmp/b", "--strict-mcp-config",
    "--settings",
]
GOLDEN_ARGV_TAIL = [
    "--system-prompt", "시스템 지침", "--session-id", "11111111-1111-1111-1111-111111111111", "--", "안녕",
]
GOLDEN_SETTINGS = {
    "hooks": {
        "PreToolUse": [{"matcher": "*", "hooks": [{
            "type": "command", "command": "<PY> <PKG>/guard/pretool/dispatch.py", "timeout": 60,
        }]}],
        "PostToolUse": [{"matcher": "*", "hooks": [{
            "type": "command", "command": "<PY> <PKG>/guard/posttool/parallel_nudge.py",
        }, {
            "type": "command", "command": "<PY> <PKG>/guard/posttool/output_cap.py",
        }, {
            "type": "command", "command": "<PY> <PKG>/guard/posttool/slow_subagent.py",
        }, {
            "type": "command", "command": "<PY> <PKG>/guard/posttool/steering.py",
        }, {
            "type": "command", "command": "<PY> <PKG>/guard/posttool/cap_notice.py",
        }, {
            "type": "command", "command": "<PY> <PKG>/guard/posttool/circuit_record.py",
        }]}, {"matcher": "REPL", "hooks": [{
            "type": "command", "command": "<PY> <PKG>/guard/posttool/lost_worker_report.py",
        }]}],
        "PostToolUseFailure": [{"matcher": "*", "hooks": [{
            "type": "command", "command": "<PY> <PKG>/guard/posttool/circuit_record.py",
        }, {
            "type": "command", "command": "<PY> <PKG>/guard/posttool/cap_notice.py",
        }]}],
        "Stop": [{"matcher": "*", "hooks": [{
            "type": "command", "command": "<PY> <PKG>/guard/finish_hook.py", "timeout": 600,
        }]}],
        "UserPromptSubmit": [{"hooks": [{
            "type": "command", "command": "<PY> <PKG>/guard/prompt_start.py", "timeout": 45,
        }]}],
    },
    "attribution": {"commit": "", "pr": ""},
}
GOLDEN_ENV = {
    "BOT_PROFILE": "shinji",
    "CI": "1",
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
    "CLAUDE_CODE_OAUTH_TOKEN": "tok",
    "CLAUDE_CODE_WEBFETCH_DEADLINE_MS": "10000",
    "CLAUDE_CODE_WEBFETCH_SILENCE_MS": "10000",
    "GH_PROMPT_DISABLED": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "HOME": "/tmp",
    "LANG": "C",
    "MCP_TOOL_TIMEOUT": "10000",
    "PATH": "/bin",
}
RESULT_PAYLOAD: dict[str, Any] = {
    "type": "result", "subtype": "success", "is_error": False, "result": "안녕하세요", "session_id": "s-1",
    "num_turns": 2, "duration_ms": 1500,
    "usage": {
        "input_tokens": 10, "output_tokens": 20, "cache_creation_input_tokens": 3, "cache_read_input_tokens": 4,
    },
}


def _split_argv(argv: list[str]) -> tuple[list[str], dict[str, Any], list[str]]:
    index = argv.index("--settings")
    settings = json.loads(argv[index + 1].replace(sys.executable, "<PY>").replace(PACKAGE_DIR, "<PKG>"))
    return argv[: index + 1], settings, argv[index + 2 :]


def _variants() -> list[EngineRequest]:
    return [request(), request(interactive_session=False)]


class TestRequestField:
    def test_default_is_false_and_field_is_last(self) -> None:
        fields = dataclasses.fields(EngineRequest)
        assert fields[-1].name == "interactive_session"
        assert fields[-1].default is False
        assert request().interactive_session is False


class TestBuildCommandGolden:
    def test_argv_matches_golden_with_field_absent_and_false(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        for req in _variants():
            head, settings, tail = _split_argv(engine.build_command(req))
            assert head == GOLDEN_ARGV_HEAD
            assert settings == GOLDEN_SETTINGS
            assert tail == GOLDEN_ARGV_TAIL

    def test_argv_is_identical_between_absent_and_false(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        absent, explicit = (engine.build_command(req) for req in _variants())
        assert absent == explicit


class TestEnvGolden:
    def test_env_policy_output_matches_golden(self) -> None:
        source = {"PATH": "/bin", "HOME": "/tmp", "CI": "1", "CLAUDE_CODE_OAUTH_TOKEN": "tok",
                  "SECRET": "x", "LANG": "C"}
        env = ClaudeEnvironmentPolicy("shinji").build(source)
        env.pop("RIPGREP_CONFIG_PATH", None)
        env.pop("CURL_HOME", None)
        assert env == GOLDEN_ENV


class TestParseGolden:
    def test_success_payload(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        response = engine.parse(json.dumps(RESULT_PAYLOAD), "", 0)
        assert response.ok is True
        assert response.body == "안녕하세요"
        assert response.session_id == "s-1"
        assert response.turns == 2
        assert response.elapsed == 1.5
        assert response.elapsed_source == ElapsedSource.ENGINE
        assert response.usage == Usage(input_tokens=10, output_tokens=20, cache_creation_tokens=3,
                                       cache_read_tokens=4)
        assert response.failure_reason is None

    def test_garbage_output_is_nonzero_exit_failure(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        response = engine.parse("이상한 출력", "에러", 1)
        assert response.ok is False
        assert response.failure_reason == "nonzero_exit"
        assert response.raw == {"stdout": "이상한 출력", "stderr": "에러", "returncode": 1}

    def test_error_payload_keeps_session_and_usage(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        response = engine.parse(json.dumps({**RESULT_PAYLOAD, "is_error": True, "result": "x"}), "", 1)
        assert response.ok is False
        assert response.session_id == "s-1"
        assert response.usage is not None
        assert response.failure_reason == "nonzero_exit"


class TestWantsInteractive:
    def _engine(self, tmp_path: Path, **options: Any) -> ClaudeEngine:
        return ClaudeEngine(claude_profile(tmp_path, options=options), SETTINGS)

    def test_on_only_with_exact_option_and_request_flag(self, tmp_path: Path) -> None:
        engine = self._engine(tmp_path, dm_session="interactive")
        assert engine.wants_interactive(request(interactive_session=True)) is True
        assert engine.wants_interactive(request()) is False

    def test_missing_option_is_off_without_warning(self, tmp_path: Path, caplog: Any) -> None:
        engine = self._engine(tmp_path)
        with caplog.at_level("WARNING"):
            assert engine.wants_interactive(request(interactive_session=True)) is False
        assert "dm_session" not in caplog.text

    def test_other_values_are_off_and_warned_once(self, tmp_path: Path, caplog: Any) -> None:
        dm_session_module._warned.clear()
        for value in (True, "channel", "Interactive", 1, None):
            engine = self._engine(tmp_path, dm_session=value)
            with caplog.at_level("WARNING"):
                caplog.clear()
                assert engine.wants_interactive(request(interactive_session=True)) is False
                assert engine.wants_interactive(request(interactive_session=True)) is False
            assert len(caplog.records) == 1, value

    def test_non_claude_engine_name_is_off(self, tmp_path: Path) -> None:
        engine_class = named(ClaudeEngine, "other")
        engine = engine_class(claude_profile(tmp_path, options={"dm_session": "interactive"}), SETTINGS)
        assert engine.wants_interactive(request(interactive_session=True)) is False

    def test_claude_as_fallback_is_off(self, tmp_path: Path) -> None:
        profile = profile_with(
            {"type": "codex", "binary": "codex", "model": "m", "options": {"dm_session": "interactive"}},
            fallback={"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            tmp_path=tmp_path,
        )
        engine = ClaudeEngine(profile, SETTINGS)
        assert engine.wants_interactive(request(interactive_session=True)) is False


class TestRollbackByRemovingOption:
    """Removing dm_session from the profile hands the same session id back to `claude -p`."""

    SESSION_ID = "11111111-1111-1111-1111-111111111111"

    def _owner_dm_turn(self) -> EngineRequest:
        return request(session_id=self.SESSION_ID, resume=True, interactive_session=True)

    def test_option_on_goes_interactive_then_option_removed_resumes_same_id_with_p(self, tmp_path: Path) -> None:
        turn = self._owner_dm_turn()
        on = ClaudeEngine(claude_profile(tmp_path, options={"dm_session": "interactive"}), SETTINGS)
        assert on.wants_interactive(turn) is True
        assert on.transport_for(turn) is not None

        off = ClaudeEngine(claude_profile(tmp_path, options={}), SETTINGS)
        assert off.wants_interactive(turn) is False
        assert off.transport_for(turn) is None
        argv = off.build_command(turn)
        assert argv[:2] == ["claude", "-p"]
        assert argv[argv.index("--resume") + 1] == self.SESSION_ID
        assert "--session-id" not in argv

    def test_removed_option_argv_is_byte_identical_to_the_profile_that_never_had_it(self, tmp_path: Path) -> None:
        turn = self._owner_dm_turn()
        never = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        removed = ClaudeEngine(claude_profile(tmp_path, options={"accounts": ["a"]}), SETTINGS)
        assert never.transport_for(turn) is None
        assert removed.transport_for(turn) is None
        assert removed.build_command(turn) == never.build_command(turn)
        # Same record, option still on: only the transport differs, the argv builder is shared.
        on = ClaudeEngine(claude_profile(tmp_path, options={"dm_session": "interactive"}), SETTINGS)
        assert on.build_command(turn) == never.build_command(turn)
