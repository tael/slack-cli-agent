"""Engine output streaming and forced kill at the deadline, including child processes."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest

from slack_cli_agent.engine import stream
from slack_cli_agent.engine.stream import run_streaming


def _is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class TestNormalShutdown:
    def test_passes_stdout_line_by_line_and_collects_the_result(self, tmp_path) -> None:
        line_text: list[str] = []

        result = run_streaming(
            [sys.executable, "-c", "print('첫줄'); print('둘째줄')"],
            cwd=str(tmp_path),
            timeout=30,
            env=None,
            on_stdout_line=line_text.append,
        )

        assert result.returncode == 0
        assert [received.strip() for received in line_text] == ["첫줄", "둘째줄"]
        assert "둘째줄" in result.stdout


class TestExecutionWithoutCallback:
    def test_collects_output_even_without_callback(self, tmp_path) -> None:
        body = "import sys; print('본문'); print('오류', file=sys.stderr)"
        result = run_streaming(
            [sys.executable, "-c", body], cwd=str(tmp_path), timeout=30, env=None,
        )

        assert result.returncode == 0
        assert "본문" in result.stdout
        assert "오류" in result.stderr

    def test_kills_over_restriction_even_without_callback(self, tmp_path) -> None:
        start = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            run_streaming(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=str(tmp_path),
                timeout=0.3,
                env=None,
            )

        assert time.monotonic() - start < 10


class TestLimitExceeded:
    def test_exceeding_the_limit_kills_the_process_and_raises_timeoutexpired(self, tmp_path) -> None:
        start = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            run_streaming(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=str(tmp_path),
                timeout=0.3,
                env=None,
                on_stdout_line=lambda line: None,
            )

        assert time.monotonic() - start < 10

    def test_output_received_up_to_the_limit_is_carried_in_the_exception(self, tmp_path) -> None:
        body = "import time; print('받은줄', flush=True); time.sleep(30)"
        with pytest.raises(subprocess.TimeoutExpired) as exception_raised:
            run_streaming(
                [sys.executable, "-c", body],
                cwd=str(tmp_path),
                timeout=1.0,
                env=None,
                on_stdout_line=lambda line: None,
            )

        assert "받은줄" in (exception_raised.value.output or "")

    def test_children_started_by_engine_die_together(self, tmp_path) -> None:
        body = (
            "import subprocess, sys, time;"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']);"
            "print(child.pid, flush=True);"
            "time.sleep(30)"
        )
        grandchild: list[int] = []
        with pytest.raises(subprocess.TimeoutExpired):
            run_streaming(
                [sys.executable, "-c", body],
                cwd=str(tmp_path),
                timeout=1.0,
                env=None,
                on_stdout_line=lambda line: grandchild.append(int(line.strip())),
            )

        assert grandchild, "자식 pid 를 못 받았다"
        dead = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not _is_alive(grandchild[0]):
                dead = True
                break
            time.sleep(0.05)
        if not dead:
            os.kill(grandchild[0], signal.SIGKILL)
        assert dead is True


def _wait_for_death(pid: int, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _is_alive(pid):
            return True
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    return False


class TestTwoStageShutdown:
    def test_sends_sigterm_first_at_the_deadline_to_leave_time_for_cleanup(self, tmp_path) -> None:
        body = (
            "import signal, sys, time\n"
            "def 정리(*_):\n"
            "    print('정리하고끝', flush=True)\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, 정리)\n"
            "print('시작', flush=True)\n"
            "time.sleep(30)\n"
        )
        with pytest.raises(subprocess.TimeoutExpired) as exception_raised:
            run_streaming([sys.executable, "-c", body], cwd=str(tmp_path), timeout=1.0, env=None)

        assert "정리하고끝" in (exception_raised.value.output or "")

    def test_ignoring_sigterm_ends_with_sigkill_after_grace(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(stream, "TERM_GRACE_SEC", 0.5)
        body = (
            "import signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('시작', flush=True)\n"
            "time.sleep(30)\n"
        )
        start = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            run_streaming([sys.executable, "-c", body], cwd=str(tmp_path), timeout=1.0, env=None)

        assert time.monotonic() - start < 8

    def test_child_ignoring_sigterm_gets_sigkill_when_reader_finishes_first(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(stream, "TERM_GRACE_SEC", 0.5)
        body = (
            "import subprocess, sys, time\n"
            "자식 = 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'\n"
            "child = subprocess.Popen([sys.executable, '-c', 자식], stdout=subprocess.DEVNULL)\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(30)\n"
        )
        grandchild: list[int] = []
        with pytest.raises(subprocess.TimeoutExpired):
            run_streaming(
                # The timeout has to outlast two interpreter starts under load;
                # at 1.5 s a CI job killed the parent before the pid line.
                [sys.executable, "-c", body], cwd=str(tmp_path), timeout=6.0, env=None,
                on_stdout_line=lambda line: grandchild.append(int(line.strip())),
            )

        assert grandchild, "자식 pid 를 못 받았다"
        assert _wait_for_death(grandchild[0]) is True


class TestOutputCollectionLimit:
    def test_child_holding_pipe_remaining_marks_truncation_and_cleans_up_group(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(stream, "_DRAIN_TIMEOUT_SEC", 0.3)
        body = (
            "import subprocess, sys\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            "print(child.pid, flush=True)\n"
        )
        start = time.monotonic()
        result = run_streaming([sys.executable, "-c", body], cwd=str(tmp_path), timeout=30, env=None)

        assert time.monotonic() - start < 8
        assert result.returncode == 0
        assert result.output_truncated is True
        grandchild = int(result.stdout.split()[0])
        assert _wait_for_death(grandchild) is True

    def test_finishing_in_time_is_not_a_truncation(self, tmp_path) -> None:
        result = run_streaming([sys.executable, "-c", "print('끝')"], cwd=str(tmp_path), timeout=30, env=None)

        assert result.output_truncated is False
