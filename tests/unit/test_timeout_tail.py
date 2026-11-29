"""On timeout the engine output tail is kept in logs only; FailureDetail carries just its length."""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

import pytest
from test_engine import SETTINGS, RecordingEngine, claude_profile, request, 통과정책

from slack_cli_agent.engine.runner import TAIL_CHARS, EngineRunner, tail_chars
from slack_cli_agent.engine.stream import run_streaming


class TestTailChars:
    def test_짧으면_그대로(self) -> None:
        assert tail_chars("abc") == "abc"

    def test_길면_꼬리만(self) -> None:
        text = "x" * (TAIL_CHARS + 50)
        got = tail_chars(text)
        assert len(got) == TAIL_CHARS
        assert got == text[-TAIL_CHARS:]

    def test_빈값은_빈값(self) -> None:
        assert tail_chars("") == ""
        assert tail_chars(None) == ""


class TestStreamTimeoutCarriesOutput:
    def test_중단_시_모은_출력을_예외에_싣는다(self, tmp_path: Path) -> None:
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
            SETTINGS, subprocess_runner=fake, environment_policy=통과정책()
        )

    def test_꼬리_출력을_로그로_남기고_분량을_센다(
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

    def test_출력이_없으면_조용히_넘어간다(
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
