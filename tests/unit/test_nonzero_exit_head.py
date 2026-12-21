"""Keep the head of stdout/stderr when an engine run exits nonzero.

Only the exit code used to survive, so there was no way to see why the CLI failed. The raw
output goes to the log only, never into FailureDetail.
"""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime
from pathlib import Path

import pytest
from test_engine import SETTINGS, RecordingEngine, claude_profile, pass_policy, request

from slack_cli_agent.core.timezones import KST
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.claude_accounts import ClaudeAccountRotation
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
        assert joined.count("(") == joined.count(")")
        assert "OUTHEAD" in joined
        assert "ERRHEAD boom" in joined
        assert "OUTEND" in joined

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



class TestLimitMessageAtTheTail:
    """A stream-json run opens with a long init event; the limit text is the last line."""

    LIMIT_TEXT = "You've hit your limit · resets 3pm (Asia/Seoul)"

    def _stdout(self) -> str:
        init = json.dumps({"type": "system", "subtype": "init", "skills": ["s" * (HEAD_CHARS + 500)]})
        result = json.dumps({
            "type": "result", "subtype": "success", "is_error": True,
            "api_error_status": 429, "result": self.LIMIT_TEXT,
        }, ensure_ascii=False)
        return init + "\n" + result + "\n"

    def test_log_keeps_the_limit_text(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        runner = _runner(self._stdout(), "", 1)
        with caplog.at_level(logging.WARNING):
            resp = runner.run(engine, request())
        assert resp.failure_reason == "usage_limit"
        joined = " ".join(r.getMessage() for r in caplog.records)
        assert "hit your limit · resets 3pm (Asia/Seoul)" in joined

    def test_cooldown_ends_at_the_reset_time(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        resp = _runner(self._stdout(), "", 1).run(engine, request())
        limit = engine.detect_usage_limit(resp)
        assert limit is not None
        now = datetime(2030, 1, 1, 10, 0, tzinfo=KST).timestamp()
        account_file = tmp_path / "account"
        account_file.write_text("company\n")
        rotation = ClaudeAccountRotation(
            ("company", "personal"), account_file, tmp_path / "state.json", clock=lambda: now,
        )
        until = rotation.mark_limited("company", limit.detail)
        assert until == datetime(2030, 1, 1, 15, 0, tzinfo=KST).timestamp()
