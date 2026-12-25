"""What a timed-out or failed engine run still reports.

The session ID and the tokens spent are the CLI's, not ours; dropping them on
a failure loses the spend in the audit row and points the slow-request report
at a provisional ID that names no transcript.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import EngineRequest, EngineResponse, Usage
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.environment import EngineEnvironmentPolicy
from slack_cli_agent.engine.runner import OUTPUT_TRUNCATED_RAW_KEY, EngineRunner
from slack_cli_agent.engine.stream import StreamedProcess

SETTINGS = RuntimeSettings()


class pass_policy(EngineEnvironmentPolicy):
    def __init__(self) -> None:
        super().__init__("test")

    def _base_env(self, source_env: Mapping[str, str]) -> dict[str, str]:
        return dict(source_env)


def _profile(tmp_path: Path, primary: dict[str, Any]) -> Profile:
    return Profile.from_dict({
        "name": "t",
        "primary_engine": primary,
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "state_dir": str(tmp_path / "state"),
    })


def _request(workdir: Path, **overrides: Any) -> EngineRequest:
    base: dict[str, Any] = {
        "prompt": "안녕", "system_prompt": "s",
        "session_id": "11111111-1111-1111-1111-111111111111", "resume": False,
        "model": "m", "effort": "medium", "workdir": workdir,
    }
    base.update(overrides)
    return EngineRequest(**base)


class command_pinned_codex(CodexEngine):
    def prepare(self, request: EngineRequest) -> None:
        return None

    def build_command(self, request: EngineRequest) -> list[str]:
        return ["codex"]


class command_pinned_claude(ClaudeEngine):
    def prepare(self, request: EngineRequest) -> None:
        return None

    def build_command(self, request: EngineRequest) -> list[str]:
        return ["claude"]


def _timeout_runner(stdout: str, stderr: str = "") -> EngineRunner:
    def fake_subprocess(cmd, cwd, timeout, env=None, on_stdout_line=None):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout, output=stdout, stderr=stderr)

    return EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())


def _claude_result(**overrides: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "result", "subtype": "error_during_execution", "is_error": True,
        "result": "", "session_id": "sess-real", "num_turns": 4,
        "usage": {"input_tokens": 30, "output_tokens": 12},
        "modelUsage": {"claude-sonnet-5": {"inputTokens": 30, "outputTokens": 12}},
    }
    event.update(overrides)
    return event


class TestTimeoutPartialOutput:
    def test_codex_partial_output_carries_thread_and_tokens(self, tmp_path: Path) -> None:
        engine = command_pinned_codex(_profile(tmp_path, {"type": "codex", "binary": "codex", "model": "m"}), SETTINGS)
        portion = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-real"}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 9}}),
        ])

        resp = _timeout_runner(portion).run(engine, _request(tmp_path))

        assert resp.ok is False
        assert resp.failure_reason == "timeout"
        assert resp.session_id == "th-real"
        assert resp.usage is not None and resp.usage.input_tokens == 50

    def test_claude_result_present_carries_session_and_tokens(self, tmp_path: Path) -> None:
        profile = _profile(tmp_path, {"type": "claude", "binary": "claude", "model": "m", "options": {"sdk": False}})
        engine = command_pinned_claude(profile, SETTINGS)

        resp = _timeout_runner(json.dumps(_claude_result())).run(engine, _request(tmp_path))

        assert resp.failure_reason == "timeout"
        assert resp.session_id == "sess-real"
        assert resp.usage is not None and resp.usage.output_tokens == 12
        assert resp.turns == 4
        assert resp.model_usage is not None and "claude-sonnet-5" in resp.model_usage

    def test_body_and_failure_reason_stay_timeout(self, tmp_path: Path) -> None:
        profile = _profile(tmp_path, {"type": "claude", "binary": "claude", "model": "m", "options": {"sdk": False}})
        engine = command_pinned_claude(profile, SETTINGS)

        resp = _timeout_runner(json.dumps(_claude_result(result="중간 답"))).run(engine, _request(tmp_path))

        assert resp.ok is False
        assert "시간이 오래 걸려" in resp.body
        assert resp.failure_detail.timeout_sec is not None

    def test_timeout_response_comes_out_even_if_parser_raises(self, tmp_path: Path) -> None:
        class raising_codex(command_pinned_codex):
            def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
                raise ValueError("깨진 출력")

        engine = raising_codex(_profile(tmp_path, {"type": "codex", "binary": "codex", "model": "m"}), SETTINGS)

        resp = _timeout_runner("{깨짐").run(engine, _request(tmp_path))

        assert resp.failure_reason == "timeout"
        assert resp.session_id is None
        assert resp.usage is None

    def test_no_output_does_not_call_the_parser(self, tmp_path: Path) -> None:
        invoked: list[str] = []

        class recording_codex(command_pinned_codex):
            def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
                invoked.append(stdout)
                return super().parse(stdout, stderr, returncode)

        engine = recording_codex(_profile(tmp_path, {"type": "codex", "binary": "codex", "model": "m"}), SETTINGS)

        resp = _timeout_runner("").run(engine, _request(tmp_path))

        assert resp.failure_reason == "timeout"
        assert invoked == []


class TestClaudeAbnormalTermination:
    def _engine(self, tmp_path: Path) -> ClaudeEngine:
        primary = {"type": "claude", "binary": "claude", "model": "m", "options": {"sdk": False}}
        return ClaudeEngine(_profile(tmp_path, primary), SETTINGS)

    def test_result_event_carries_session_and_tokens(self, tmp_path: Path) -> None:
        resp = self._engine(tmp_path).parse(json.dumps(_claude_result()), "", 1)

        assert resp.failure_reason == "nonzero_exit"
        assert resp.session_id == "sess-real"
        assert isinstance(resp.usage, Usage)
        assert (resp.usage.input_tokens, resp.usage.output_tokens) == (30, 12)
        assert resp.turns == 4

    def test_rejection_also_carries_session_and_token(self, tmp_path: Path) -> None:
        event = _claude_result(result="safeguards flagged this message. Details: [cyber_harm]")

        resp = self._engine(tmp_path).parse(json.dumps(event), "", 1)

        assert resp.failure_reason == "model_refusal"
        assert resp.session_id == "sess-real"
        assert resp.usage is not None and resp.usage.input_tokens == 30

    def test_without_result_it_is_left_blank(self, tmp_path: Path) -> None:
        resp = self._engine(tmp_path).parse("죽었다", "", 1)

        assert resp.failure_reason == "nonzero_exit"
        assert resp.session_id is None
        assert resp.usage is None


class TestOutputCollectionTruncation:
    def test_truncated_collection_leaves_marker_in_response_raw(self, tmp_path: Path) -> None:
        engine = command_pinned_codex(_profile(tmp_path, {"type": "codex", "binary": "codex", "model": "m"}), SETTINGS)
        output = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "답"}}),
        ])

        def fake_subprocess(cmd, cwd, timeout, env=None, on_stdout_line=None):
            return StreamedProcess(cmd, 0, output, "", output_truncated=True)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        resp = runner.run(engine, _request(tmp_path))

        assert resp.raw.get(OUTPUT_TRUNCATED_RAW_KEY) is True

    def test_a_collection_finished_in_time_has_no_marker(self, tmp_path: Path) -> None:
        engine = command_pinned_codex(_profile(tmp_path, {"type": "codex", "binary": "codex", "model": "m"}), SETTINGS)
        output = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "답"}})

        def fake_subprocess(cmd, cwd, timeout, env=None, on_stdout_line=None):
            return StreamedProcess(cmd, 0, output, "", output_truncated=False)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=pass_policy())
        resp = runner.run(engine, _request(tmp_path))

        assert OUTPUT_TRUNCATED_RAW_KEY not in resp.raw
