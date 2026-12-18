"""An out-of-credits codex workspace counts as a usage limit.

It is an account-level wall like a usage limit, so every later request fails the same way and
FallbackEngine must switch engines. detect_usage_limit used to return None and let it end as
an ordinary failure.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from engine_support import named
from test_engine import (
    SETTINGS,
    FakeCompleted,
    RecordingEngine,
    codex_profile,
    pass_policy,
    request,
)

from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.runner import EngineRunner, FallbackEngine
from slack_cli_agent.engine.switcher import EngineSwitcher

#: JSONL shape `codex exec --json` emits when it ends out of credits.
CREDIT_STDOUT = "\n".join([
    json.dumps({"type": "thread.started", "thread_id": "th-credit"}),
    json.dumps({"type": "error", "message": "Your workspace is out of credits."}),
    json.dumps({"type": "turn.failed",
                "error": {"message": "Your workspace is out of credits."}}),
])


def _engine(tmp_path: Path) -> CodexEngine:
    return CodexEngine(codex_profile(tmp_path), SETTINGS)

#: A turn whose tool output merely mentions credits, failing for another reason.
TOOL_OUTPUT_STDOUT = "\n".join([
    json.dumps({"type": "thread.started", "thread_id": "th-tool"}),
    json.dumps({"type": "item.completed", "item": {
        "type": "command_execution", "command": "grep -n CODEX_CREDIT_HINTS bot.py",
        "aggregated_output":
            '2500:CODEX_CREDIT_HINTS = ("workspace is out of credits", "out of credits")\n',
        "exit_code": 0, "status": "completed"}}),
    json.dumps({"type": "item.completed", "item": {
        "type": "mcp_tool_call", "server": "slack", "tool": "conversations_add_message",
        "status": "completed"}}),
    json.dumps({"type": "item.completed", "item": {
        "type": "agent_message", "text": "out of credits 문구를 찾았습니다."}}),
    json.dumps({"type": "error", "message": "stream disconnected before completion"}),
    json.dumps({"type": "turn.failed",
                "error": {"message": "stream disconnected before completion"}}),
])


class TestCreditExhaustionVerdict:
    def test_credit_exhaustion_is_usage_limit(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        response = engine.parse(CREDIT_STDOUT, "", 1)
        limit = engine.detect_usage_limit(response)
        assert limit is not None
        assert "out of credits" in limit.detail.lower()

    def test_judges_even_if_it_appears_in_stderr(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        response = engine.parse("", "ERROR: workspace is out of credits", 1)
        assert engine.detect_usage_limit(response) is not None

    def test_general_failure_is_not_a_limit(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        response = engine.parse("", "그냥 실패", 1)
        assert engine.detect_usage_limit(response) is None

    def test_mcp_401_is_not_limit(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        stderr = "ERROR rmcp::transport: MCP server notion: 401 Unauthorized"
        response = engine.parse("", stderr, 1)
        assert engine.detect_usage_limit(response) is None

    def test_limit_phrase_in_successful_answer_is_not_a_limit(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-ok"}),
            json.dumps({"type": "item.completed", "item": {
                "type": "agent_message", "text": "out of credits 는 크레딧 소진 문구입니다."}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1}}),
        ])
        response = engine.parse(stdout, "", 0)
        assert response.ok
        assert engine.detect_usage_limit(response) is None

    def test_no_verdict_from_failure_body_alone(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        response = EngineResponse(
            ok=False, body="out of credits 가 무슨 뜻인지 물어보셨습니다.", session_id=None,
            model_actual=None, elapsed=0.0, turns=None, usage=None,
            raw={"stderr": "timeout after 600s"}, failure_reason="timeout",
        )
        assert engine.detect_usage_limit(response) is None


    def test_does_not_judge_by_the_phrases_of_tool_output_and_model_messages(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        response = engine.parse(TOOL_OUTPUT_STDOUT, "", 1)
        assert not response.ok
        assert engine.detect_usage_limit(response) is None

    def test_judges_even_with_only_a_turn_failed_error_message(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-credit"}),
            json.dumps({"type": "turn.failed",
                        "error": {"message": "Your workspace is out of credits."}}),
        ])
        limit = engine.detect_usage_limit(engine.parse(stdout, "", 1))
        assert limit is not None
        assert limit.detail == "Your workspace is out of credits."


class TestSwitchesToFallbackEngineWhenCreditsExhausted:
    def test_fallback_engine_answers_with_secondary(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        primary = _engine(tmp_path)
        secondary = named(RecordingEngine, "claude")(profile, SETTINGS)
        switcher = EngineSwitcher(tmp_path / "engine_state.json")

        def fake(cmd: list[str], cwd: Any, timeout: Any, **kwargs: Any) -> FakeCompleted:
            if cmd[0] == "fake-bin":
                return FakeCompleted(stdout="2차 답", returncode=0)
            return FakeCompleted(stdout=CREDIT_STDOUT, returncode=1)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake, environment_policy=pass_policy())
        engine = FallbackEngine(primary, secondary, switcher, runner)

        response = engine.run(request(model=None))

        assert response.ok
        assert response.body == "2차 답"
        assert switcher.load().get("approval") == "approved"

    def test_a_failure_with_a_phrase_in_the_tool_output_does_not_switch(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        primary = _engine(tmp_path)
        secondary = named(RecordingEngine, "claude")(profile, SETTINGS)
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        calls: list[str] = []

        def fake(cmd: list[str], cwd: Any, timeout: Any, **kwargs: Any) -> FakeCompleted:
            calls.append(cmd[0])
            if cmd[0] == "fake-bin":
                return FakeCompleted(stdout="2차 답", returncode=0)
            return FakeCompleted(stdout=TOOL_OUTPUT_STDOUT, returncode=1)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake, environment_policy=pass_policy())
        engine = FallbackEngine(primary, secondary, switcher, runner)

        response = engine.run(request(model=None))

        assert not response.ok
        assert "fake-bin" not in calls
        assert switcher.load().get("approval") != "approved"
