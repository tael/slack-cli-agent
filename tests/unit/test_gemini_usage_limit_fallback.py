"""A gemini primary that hits its quota hands the turn to a claude fallback.

Both engines are the real adapters; only the subprocess runner is a double, so a detect_usage_limit
that goes back to returning None breaks these.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_engine import SETTINGS, FakeCompleted, pass_policy, profile_with, request

from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.runner import EngineRunner, FallbackEngine
from slack_cli_agent.engine.switcher import EngineSwitcher
from slack_cli_agent.session.manager import NO_RETRY_REASONS

pytestmark = pytest.mark.usefixtures("isolated_workdir")

QUOTA = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "gemini_quota_exhausted.json").read_text(
        encoding="utf-8"
    )
)
CLAUDE_OK = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                        "result": "claude 답", "session_id": "s-claude"})
CLAUDE_FAIL = json.dumps({"type": "result", "subtype": "success", "is_error": True,
                          "result": "boom", "session_id": "s-claude"})


class _Notifier:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def __call__(self, text: str) -> bool:
        self.sent.append(text)
        return True


def _build(tmp_path: Path, claude_stdout: str, claude_rc: int = 0):
    profile = profile_with(
        {"type": "gemini", "binary": "agy", "model": "gemini-3.8-flash"},
        fallback={"type": "claude", "binary": "claude", "model": "haiku", "options": {"sdk": False}},
        tmp_path=tmp_path,
    )
    primary = GeminiEngine(profile, SETTINGS)
    secondary = ClaudeEngine(profile, SETTINGS)
    switcher = EngineSwitcher(tmp_path / "engine_state.json")
    calls: list[list[str]] = []

    def fake(cmd: list[str], cwd: Any, timeout: Any, env: Any = None) -> FakeCompleted:
        calls.append(cmd)
        if cmd[0] == "agy":
            return FakeCompleted(
                stdout=QUOTA["stdout"], stderr=QUOTA["stderr"], returncode=QUOTA["returncode"],
            )
        return FakeCompleted(stdout=claude_stdout, returncode=claude_rc)

    runner = EngineRunner(SETTINGS, subprocess_runner=fake, environment_policy=pass_policy())
    notifier = _Notifier()
    engine = FallbackEngine(primary, secondary, switcher, runner, notify=notifier)
    return engine, switcher, calls, notifier


def _binaries(calls: list[list[str]]) -> list[str]:
    return [cmd[0] for cmd in calls]


class TestGeminiQuotaSwitchesToClaude:
    def test_probe_success_answers_on_claude_and_records_the_switch(self, tmp_path: Path) -> None:
        engine, switcher, calls, notifier = _build(tmp_path, CLAUDE_OK)

        response = engine.run(request(model=None, session_id=None))

        assert response.ok
        assert response.body == "claude 답"
        assert response.engine == "claude"
        state = switcher.load()
        assert state["approval"] == "approved"
        assert state["reason"] == "usage_limit"
        assert _binaries(calls) == ["agy", "claude", "claude"]
        assert len(notifier.sent) == 1

    def test_the_fallback_runs_on_its_own_profile_model(self, tmp_path: Path) -> None:
        engine, _switcher, calls, _notifier = _build(tmp_path, CLAUDE_OK)

        engine.run(request(model=None, session_id=None))

        claude_cmd = calls[-1]
        assert claude_cmd[claude_cmd.index("--model") + 1] == "haiku"

    def test_failed_probe_ends_in_a_user_facing_limit_notice_without_a_retry(
        self, tmp_path: Path
    ) -> None:
        engine, switcher, calls, notifier = _build(tmp_path, CLAUDE_FAIL, claude_rc=1)

        response = engine.run(request(model=None, session_id=None))

        assert not response.ok
        assert response.user_facing
        assert response.failure_reason == "usage_limit"
        assert "구독 사용 한도" in response.body
        assert switcher.load()["approval"] == "pending"
        assert _binaries(calls).count("agy") == 1
        assert len(notifier.sent) == 1
        assert "usage_limit" in NO_RETRY_REASONS
