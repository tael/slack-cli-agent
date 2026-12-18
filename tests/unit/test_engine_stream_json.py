"""Early return at the result event, and the reaping that follows it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from slack_cli_agent.engine import stream_json
from slack_cli_agent.engine.stream_json import (
    LIVE_PROCESSES,
    StreamJsonRun,
    run_until_result,
    terminate_live_stream_json,
)

RESULT = json.dumps({"type": "result", "is_error": False, "result": "ok"})


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _script(tail: str, line: str = RESULT) -> list[str]:
    body = f"import time, sys; print({line!r}, flush=True); {tail}"
    return [sys.executable, "-c", body]


def _wait_reaped(timeout: float = 15.0) -> None:
    end = time.monotonic() + timeout
    while LIVE_PROCESSES.count() and time.monotonic() < end:
        time.sleep(0.05)
    assert LIVE_PROCESSES.count() == 0


def _wait_for(path, timeout: float = 15.0) -> None:
    end = time.monotonic() + timeout
    while not path.exists() and time.monotonic() < end:
        time.sleep(0.02)
    assert path.exists()


def test_returns_at_the_result_event_while_the_process_is_still_running(tmp_path) -> None:
    release = tmp_path / "release"
    pid_file = tmp_path / "pid"
    body = "\n".join([
        "import os, time, pathlib",
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))",
        f"print({RESULT!r}, flush=True)",
        "end = time.monotonic() + 30",
        f"while not pathlib.Path({str(release)!r}).exists() and time.monotonic() < end: time.sleep(0.02)",
    ])
    done = run_until_result([sys.executable, "-c", body], str(tmp_path), 60, None, lambda _: True)

    assert done.returncode == 0
    assert '"result": "ok"' in done.stdout
    _wait_for(pid_file)
    assert _alive(int(pid_file.read_text()))
    release.write_text("go")
    _wait_reaped()


def test_waits_for_the_exit_when_the_result_is_not_final(tmp_path) -> None:
    marker = tmp_path / "exiting"
    tail = f"import pathlib; pathlib.Path({str(marker)!r}).write_text('x'); sys.exit(3)"
    done = run_until_result(_script(tail), str(tmp_path), 60, None, lambda _: False)

    assert marker.exists()
    assert done.returncode == 3


def test_a_pending_background_task_keeps_the_first_result_from_being_final(tmp_path) -> None:
    tasks = json.dumps({"type": "system", "subtype": "background_tasks_changed", "tasks": [{"id": "a"}]})
    body = (
        f"import time; print({tasks!r}, flush=True); print({RESULT!r}, flush=True); time.sleep(0.3);"
        f"print({RESULT!r}, flush=True)"
    )
    done = run_until_result([sys.executable, "-c", body], str(tmp_path), 60, None, lambda _: True)

    assert done.stdout.count('"type": "result"') == 2


def test_no_result_until_the_deadline_raises_with_partial_output(tmp_path) -> None:
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run_until_result(_script("time.sleep(30)", line="partial"), str(tmp_path), 1.0, None, lambda _: True)

    assert "partial" in (raised.value.output or "")


def test_the_deadline_still_ends_the_group_after_an_early_return(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(stream_json, "TERM_GRACE_SEC", 0.5)
    pid_file = tmp_path / "pid"
    body = (
        "import subprocess, sys, time;"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid));"
        f"print({RESULT!r}, flush=True); time.sleep(60)"
    )
    done = run_until_result([sys.executable, "-c", body], str(tmp_path), 2.0, None, lambda _: True)

    assert done.returncode == 0
    deadline = time.monotonic() + 10
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    child_pid = int(pid_file.read_text())
    _wait_reaped()
    time.sleep(0.2)
    assert not _alive(child_pid)


def test_a_process_that_exits_on_its_own_leaves_its_children_alone(tmp_path) -> None:
    pid_file = tmp_path / "pid"
    body = (
        "import subprocess, sys, time;"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'],"
        " start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL);"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid));"
        f"print({RESULT!r}, flush=True); time.sleep(0.5)"
    )
    run_until_result([sys.executable, "-c", body], str(tmp_path), 60, None, lambda _: True)
    _wait_reaped()
    child_pid = int(pid_file.read_text())
    try:
        assert _alive(child_pid)
    finally:
        os.kill(child_pid, 9)


def test_worker_shutdown_ends_a_process_that_was_handed_back(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(stream_json, "TERM_GRACE_SEC", 0.5)
    done = run_until_result(_script("time.sleep(60)"), str(tmp_path), 600, None, lambda _: True)
    assert done.returncode == 0
    assert LIVE_PROCESSES.count() == 1

    terminate_live_stream_json()

    _wait_reaped()


def _gone(pid: int, timeout: float = 15.0) -> bool:
    end = time.monotonic() + timeout
    while _alive(pid) and time.monotonic() < end:
        time.sleep(0.02)
    return not _alive(pid)


def test_a_start_that_fails_after_the_spawn_leaves_no_process_behind(tmp_path, monkeypatch) -> None:
    seen: list[tuple[int, int]] = []

    def failing_start(self) -> None:
        seen.append((self._process.pid, LIVE_PROCESSES.count()))
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(stream_json._Deadline, "start", failing_start)

    with pytest.raises(RuntimeError):
        StreamJsonRun(
            [sys.executable, "-c", "import time; time.sleep(60)"], str(tmp_path), 60, None, lambda _: True,
        )

    pid, registered = seen[0]
    assert registered == 1
    assert _gone(pid)
    assert LIVE_PROCESSES.count() == 0


def test_a_deadline_that_was_abandoned_sends_no_signal(monkeypatch) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True, text=True,
    )
    sent: list[int] = []
    monkeypatch.setattr(stream_json, "_signal_group", lambda _proc, sig: sent.append(sig))
    try:
        deadline = stream_json._Deadline(process, 60)
        deadline.abandon()
        deadline._on_deadline()
    finally:
        process.kill()
        process.wait()

    assert sent == []


def test_the_input_pipe_is_closed_when_the_process_exits_without_a_result(tmp_path) -> None:
    run = StreamJsonRun(
        [sys.executable, "-c", "import sys; sys.exit(1)"], str(tmp_path), 60, None, lambda _: True,
        stdin_input=True,
    )
    done = run.result()

    assert done.returncode == 1
    assert run._process.stdin is not None
    assert run._process.stdin.closed
