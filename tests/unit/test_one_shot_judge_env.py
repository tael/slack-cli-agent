"""One-shot judge calls run once per session, so a 1-hour cache write is
never read back, and the auto-memory index only adds input."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from slack_cli_agent.guard import finish_review as fr
from slack_cli_agent.guard import plan_start

WANTED = {"DISABLE_PROMPT_CACHING": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}


class _Capture:
    def __init__(self) -> None:
        self.env: dict[str, str] | None = None

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.env = kwargs.get("env")
        return subprocess.CompletedProcess(cmd, 0, "{}", "")


def _assert_env(env: dict[str, str] | None) -> None:
    assert env is not None
    for key, value in WANTED.items():
        assert env.get(key) == value, key


def test_answer_verify_call() -> None:
    capture = _Capture()
    fr.ModelClaimVerifier(runner=capture, executable="claude", env={})("답", "근거")
    _assert_env(capture.env)


def test_plan_check_call() -> None:
    capture = _Capture()
    fr.PlanCheckJudge(runner=capture, executable="claude", env={})([{"what": "x"}], "답", "근거")
    _assert_env(capture.env)


def test_output_check_call() -> None:
    capture = _Capture()
    fr.OutputCheckJudge(runner=capture, executable="claude", env={})({"form": "표", "items": ["a"]}, "답")
    _assert_env(capture.env)


def test_plan_start_call(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class _Popen:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            seen.update(kwargs)
            self.pid = 0
            self.returncode = 0

        def communicate(self, input: str | None = None, timeout: float | None = None) -> tuple[str, str]:  # noqa: A002
            return "{}", ""

    monkeypatch.setattr(plan_start.subprocess, "Popen", _Popen)
    plan_start._call_claude("p", "haiku", 5, {})
    _assert_env(seen.get("env"))
