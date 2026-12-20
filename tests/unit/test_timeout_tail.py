"""On timeout the engine output tail is kept in logs only; FailureDetail carries just its length."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest
from test_engine import SETTINGS, RecordingEngine, claude_profile, pass_policy, request

from slack_cli_agent.engine.runner import TAIL_CHARS, EngineRunner, tail_chars
from slack_cli_agent.engine.stream import run_streaming


class TestTailChars:
    def test_short_stays_as_is(self) -> None:
        assert tail_chars("abc") == "abc"

    def test_if_long_keep_only_the_tail(self) -> None:
        text = "x" * (TAIL_CHARS + 50)
        got = tail_chars(text)
        assert len(got) == TAIL_CHARS
        assert got == text[-TAIL_CHARS:]

    def test_blank_value_is_blank_value(self) -> None:
        assert tail_chars("") == ""
        assert tail_chars(None) == ""


class TestStreamTimeoutCarriesOutput:
    def test_on_interruption_the_collected_output_is_carried_in_the_exception(self, tmp_path: Path) -> None:
        # Markers are flushed before the sleep so they reach the pipe before the timeout.
        script = "\n".join([
            "import sys, time",
            "sys.stdout.write('OUT-MARK\\n'); sys.stdout.flush()",
            "sys.stderr.write('ERR-MARK\\n'); sys.stderr.flush()",
            "time.sleep(5)",
        ])
        seen: list[str] = []
        with pytest.raises(subprocess.TimeoutExpired) as excinfo:
            run_streaming(
                [sys.executable, "-c", script],
                cwd=str(tmp_path),
                timeout=0.6,
                env=None,
                on_stdout_line=seen.append,
            )
        assert "OUT-MARK" in (excinfo.value.stdout or "")
        assert "ERR-MARK" in (excinfo.value.stderr or "")


class TestRunnerTimeoutPreservesTail:
    def _runner_with(self, fake) -> EngineRunner:
        return EngineRunner(
            SETTINGS, subprocess_runner=fake, environment_policy=pass_policy()
        )

    def test_logs_the_tail_output_and_counts_the_volume(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        profile = claude_profile(tmp_path)
        engine = RecordingEngine(profile, SETTINGS)
        payload = "G" * (TAIL_CHARS + 200)

        def fake(cmd, cwd, timeout, env=None):
            raise subprocess.TimeoutExpired(
                cmd=cmd, timeout=timeout, output=payload, stderr="ERRTAIL"
            )

        runner = self._runner_with(fake)
        with caplog.at_level(logging.WARNING):
            resp = runner.run(engine, request())

        assert resp.ok is False
        assert resp.failure_reason == "timeout"
        assert resp.failure_detail.stdout_chars == len(payload)
        joined = " ".join(r.getMessage() for r in caplog.records)
        assert "ERRTAIL" in joined
        assert payload[-TAIL_CHARS:] in joined
        assert payload not in joined

    def test_no_output_passes_quietly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        profile = claude_profile(tmp_path)
        engine = RecordingEngine(profile, SETTINGS)

        def fake(cmd, cwd, timeout, env=None):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

        runner = self._runner_with(fake)
        with caplog.at_level(logging.WARNING):
            resp = runner.run(engine, request())

        assert resp.failure_reason == "timeout"
        assert resp.failure_detail.stdout_chars is None


class TestRunnerTimeoutKeepsInteractiveBlock:
    def test_block_in_timeout_output_reaches_raw(self, tmp_path: Path) -> None:
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        output = json.dumps({"type": "result", "interactive": {
            "execution_path": "interactive", "completion_reason": "timeout", "incomplete": True,
        }})

        def fake(cmd, cwd, timeout, env=None):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout, output=output)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake, environment_policy=pass_policy())
        resp = runner.run(engine, request())
        assert resp.failure_reason == "timeout"
        assert resp.raw["interactive"] == {
            "execution_path": "interactive", "completion_reason": "timeout", "incomplete": True,
        }

    def test_other_timeouts_keep_empty_raw(self, tmp_path: Path) -> None:
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)

        def fake(cmd, cwd, timeout, env=None):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout, output='{"type":"result"}')

        runner = EngineRunner(SETTINGS, subprocess_runner=fake, environment_policy=pass_policy())
        assert runner.run(engine, request()).raw == {"warm": {"hit": False, "miss": "none_prepared"}}


class TestRunnerTimeoutCap:
    def test_a_cap_on_the_request_lowers_the_enforced_limit(self, tmp_path: Path) -> None:
        import dataclasses

        seen: list[float] = []

        def fake(cmd, cwd, timeout, env=None):
            seen.append(timeout)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        runner = EngineRunner(SETTINGS, subprocess_runner=fake, environment_policy=pass_policy())
        runner.run(engine, dataclasses.replace(request(), timeout_sec=7.5))
        runner.run(engine, request())
        assert seen == [7.5, SETTINGS.request_timeout_sec]


class TestTimeoutLogRedactsCredentials:
    def test_anthropic_and_oauth_values_never_reach_the_log(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        ant = "sk-ant-oat01-" + "A1b2C3d4" * 6
        oauth = "CLAUDE_CODE_OAUTH_TOKEN=plainvalue123"

        def fake(cmd, cwd, timeout, env=None):
            raise subprocess.TimeoutExpired(
                cmd=cmd, timeout=timeout, output=f"x {ant}", stderr=f"env {oauth}"
            )

        runner = EngineRunner(SETTINGS, subprocess_runner=fake, environment_policy=pass_policy())
        with caplog.at_level(logging.WARNING):
            runner.run(engine, request())

        joined = " ".join(r.getMessage() for r in caplog.records)
        assert "A1b2C3d4" not in joined
        assert "plainvalue123" not in joined
        assert "CLAUDE_CODE_OAUTH_TOKEN" in joined

    def test_a_token_cut_by_the_tail_window_is_still_masked(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        ant = "sk-ant-api03-" + "Z9y8X7w6" * 8
        payload = "p" * (TAIL_CHARS - 20) + " " + ant

        def fake(cmd, cwd, timeout, env=None):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout, output=payload)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake, environment_policy=pass_policy())
        with caplog.at_level(logging.WARNING):
            runner.run(engine, request())
        assert "Z9y8X7w6" not in " ".join(r.getMessage() for r in caplog.records)
