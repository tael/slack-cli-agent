"""Keep the head of stdout/stderr when an engine run exits nonzero.

Only the exit code used to survive, so there was no way to see why the CLI failed. The raw
output goes to the log only, never into FailureDetail.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import pytest
from test_engine import SETTINGS, RecordingEngine, claude_profile, pass_policy, request

from slack_cli_agent.engine.runner import HEAD_CHARS, EngineRunner, head_chars


def _runner(stdout: str, stderr: str, returncode: int) -> EngineRunner:
    def fake(cmd, cwd, timeout, env=None, **_):
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)

    return EngineRunner(SETTINGS, subprocess_runner=fake, environment_policy=pass_policy())


class TestHeadChars:
    def test_width_is_2kb(self) -> None:
        assert HEAD_CHARS == 2000

    def test_if_long_keep_only_the_head(self) -> None:
        text = "a" * HEAD_CHARS + "TAIL"
        assert head_chars(text) == "a" * HEAD_CHARS

    def test_blank_value_is_blank_value(self) -> None:
        assert head_chars("") == ""
        assert head_chars(None) == ""


class TestRunnerLogsNonzeroHead:
    def test_leading_2kb_is_logged(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        out = "OUTHEAD" + "o" * (HEAD_CHARS + 100) + "OUTEND"
        runner = _runner(out, "ERRHEAD boom", 2)
        with caplog.at_level(logging.WARNING):
            resp = runner.run(engine, request())

        assert resp.ok is False
        joined = " ".join(r.getMessage() for r in caplog.records)
        assert "종료코드 2" in joined
        assert "OUTHEAD" in joined
        assert "ERRHEAD boom" in joined
        assert "OUTEND" not in joined

    def test_token_is_masked(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        runner = _runner("", "auth xoxb-123-abc failed", 1)
        with caplog.at_level(logging.WARNING):
            runner.run(engine, request())
        joined = " ".join(r.getMessage() for r in caplog.records)
        assert "xoxb-123-abc" not in joined
        assert "auth *** failed" in joined

    def test_success_leaves_nothing_behind(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        runner = _runner("SECRETBODY", "", 0)
        with caplog.at_level(logging.WARNING):
            resp = runner.run(engine, request())
        assert resp.ok is True
        assert "SECRETBODY" not in " ".join(r.getMessage() for r in caplog.records)

