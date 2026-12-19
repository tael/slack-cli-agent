"""A turn's cancel token ends the engine processes spawned under it, and only those."""

from __future__ import annotations

import signal
import sys
import threading
from pathlib import Path

import pytest
from test_claude_interactive_transport import Harness, hook

from slack_cli_agent.engine import stream
from slack_cli_agent.engine.claude_interactive.pty_driver import FakePtyBackend
from slack_cli_agent.engine.stream import StreamedProcess, run_streaming
from slack_cli_agent.engine.stream_json import LIVE_PROCESSES, StreamJsonRun
from slack_cli_agent.engine.turn_cancel import TurnCancel, holding_cancel, register_kill, turn_stopped

SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]
WAIT_SEC = 15.0


UP_SCRIPT = [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"]


def run_under(
    cancel: TurnCancel, cmd: list[str], cwd: Path, out: list[StreamedProcess], up: threading.Event | None = None,
) -> threading.Thread:
    def work() -> None:
        with holding_cancel(cancel):
            out.append(run_streaming(cmd, str(cwd), 120, None, (lambda _line: up.set()) if up else None))

    thread = threading.Thread(target=work)
    thread.start()
    return thread


@pytest.fixture(autouse=True)
def quick_grace(monkeypatch):
    monkeypatch.setattr(stream, "TERM_GRACE_SEC", 0.5)


class TestToken:
    def test_cancel_runs_each_registered_kill_once(self) -> None:
        cancel = TurnCancel()
        calls: list[str] = []
        cancel.register(lambda: calls.append("a"))
        cancel.register(lambda: calls.append("b"))

        cancel.cancel()
        cancel.cancel()

        assert calls == ["a", "b"]
        assert cancel.cancelled

    def test_a_kill_registered_after_the_cancel_runs_at_once(self) -> None:
        cancel = TurnCancel()
        cancel.cancel()
        calls: list[str] = []

        cancel.register(lambda: calls.append("late"))

        assert calls == ["late"]

    def test_a_withdrawn_kill_does_not_run(self) -> None:
        cancel = TurnCancel()
        calls: list[str] = []
        cancel.register(lambda: calls.append("a"))()

        cancel.cancel()

        assert calls == []

    def test_a_failing_kill_does_not_stop_the_others(self) -> None:
        cancel = TurnCancel()
        calls: list[str] = []

        def broken() -> None:
            raise OSError("gone")

        cancel.register(broken)
        cancel.register(lambda: calls.append("b"))
        cancel.cancel()

        assert calls == ["b"]

    def test_without_a_turn_registering_does_nothing(self) -> None:
        register_kill(lambda: pytest.fail("no turn is open"))()
        assert turn_stopped() is False

    def test_turn_stopped_follows_the_current_thread_token(self) -> None:
        cancel = TurnCancel()
        with holding_cancel(cancel):
            assert turn_stopped() is False
            cancel.cancel()
            assert turn_stopped() is True
        assert turn_stopped() is False


class TestRunStreaming:
    def test_a_cancel_ends_the_running_group(self, tmp_path) -> None:
        up = threading.Event()
        cancel, out = TurnCancel(), list[StreamedProcess]()
        thread = run_under(cancel, UP_SCRIPT, tmp_path, out, up)
        assert up.wait(WAIT_SEC)

        cancel.cancel()
        thread.join(WAIT_SEC)

        assert not thread.is_alive()
        assert out[0].returncode == -signal.SIGTERM

    def test_an_already_cancelled_token_ends_the_process_at_spawn(self, tmp_path) -> None:
        cancel, out = TurnCancel(), list[StreamedProcess]()
        cancel.cancel()

        thread = run_under(cancel, SLEEPER, tmp_path, out)
        thread.join(WAIT_SEC)

        assert not thread.is_alive()
        assert out[0].returncode != 0

    def test_another_turns_process_is_left_running(self, tmp_path) -> None:
        stopped_up, other_up = threading.Event(), threading.Event()
        stopped, other = TurnCancel(), TurnCancel()
        stopped_out: list[StreamedProcess] = []
        other_out: list[StreamedProcess] = []
        first = run_under(stopped, UP_SCRIPT, tmp_path, stopped_out, stopped_up)
        second = run_under(other, UP_SCRIPT, tmp_path, other_out, other_up)
        assert stopped_up.wait(WAIT_SEC)
        assert other_up.wait(WAIT_SEC)

        stopped.cancel()
        first.join(WAIT_SEC)

        assert not first.is_alive()
        assert second.is_alive()
        other.cancel()
        second.join(WAIT_SEC)
        assert other_out[0].returncode == -signal.SIGTERM

    def test_a_run_that_finished_leaves_no_kill_behind(self, tmp_path) -> None:
        cancel = TurnCancel()
        with holding_cancel(cancel):
            done = run_streaming([sys.executable, "-c", "print('ok')"], str(tmp_path), 30, None)

        assert done.returncode == 0
        assert cancel._kills == []


class TestStreamJsonRun:
    def test_a_cancel_ends_the_process_and_releases_it(self, tmp_path) -> None:
        cancel = TurnCancel()
        with holding_cancel(cancel):
            run = StreamJsonRun(SLEEPER, str(tmp_path), 120, None, lambda _line: False)

        cancel.cancel()
        result = run.result()

        assert result.returncode == -signal.SIGTERM
        assert LIVE_PROCESSES.count() == 0

    def test_an_already_cancelled_token_ends_the_early_process_at_spawn(self, tmp_path) -> None:
        cancel = TurnCancel()
        cancel.cancel()
        with holding_cancel(cancel):
            run = StreamJsonRun(SLEEPER, str(tmp_path), 120, None, lambda _line: False)

        assert run.result().returncode == -signal.SIGTERM


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    (tmp_path / "cwd").mkdir()
    return Harness(tmp_path)


class TestInteractiveTransport:
    def test_a_cancel_terminates_the_backend(self, harness: Harness) -> None:
        cancel = TurnCancel()

        def on_read(turn_dir: Path, now: float, _backend: FakePtyBackend) -> None:
            if now >= 1 and not list(turn_dir.glob("UserPromptSubmit-*")):
                hook(turn_dir, "UserPromptSubmit", 1)
            if now >= 3:
                cancel.cancel()

        harness.on_read = on_read

        with holding_cancel(cancel):
            harness.run()

        assert harness.backends[0].terminate_graces[0] == 0.5
        assert harness.clock.now() < 10

    def test_an_already_cancelled_token_terminates_the_backend_at_spawn(self, harness: Harness) -> None:
        cancel = TurnCancel()
        cancel.cancel()

        with holding_cancel(cancel):
            harness.run()

        assert harness.backends[0].terminate_graces[0] == 0.5
