from __future__ import annotations

import os
import resource
import socket
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from test_worker import BlockingHandler, FakeHandler, ctx, make_worker

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.ingress import IngressService
from slack_cli_agent.core.wake import WakeListener, WakeSender


@pytest.fixture
def short_dir() -> Any:
    """AF_UNIX paths are limited to about 100 bytes, which pytest's short_dir can exceed."""
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        yield Path(name)


def _sock_path(tmp_path: Path) -> Path:
    return tmp_path / "w.sock"


SELECT_FD_LIMIT = 1024


@pytest.fixture
def high_fd_numbers() -> Any:
    """Fills low descriptor numbers, as a leaking process does, so new sockets land past select()'s limit."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = SELECT_FD_LIMIT + 64
    if hard != resource.RLIM_INFINITY and hard < wanted:
        pytest.skip("the descriptor limit cannot be raised past select()'s range")
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, wanted), hard))
    held: list[int] = []
    try:
        while True:
            fd = os.dup(0)
            held.append(fd)
            if fd > SELECT_FD_LIMIT:
                break
        yield
    finally:
        for fd in held:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


class TestWakeSocket:
    def test_a_notice_ends_the_wait_at_once(self, short_dir: Path) -> None:
        listener = WakeListener(_sock_path(short_dir))
        try:
            WakeSender(_sock_path(short_dir)).notify()
            started = time.monotonic()
            assert listener.wait(5.0) is True
            assert time.monotonic() - started < 1.0
        finally:
            listener.close()

    def test_a_notice_is_heard_by_a_listener_whose_descriptor_is_past_the_select_range(
        self, short_dir: Path, high_fd_numbers: None
    ) -> None:
        listener = WakeListener(_sock_path(short_dir))
        try:
            WakeSender(_sock_path(short_dir)).notify()
            started = time.monotonic()
            assert listener.wait(5.0) is True
            assert time.monotonic() - started < 1.0
        finally:
            listener.close()

    def test_with_no_notice_the_wait_runs_out(self, short_dir: Path) -> None:
        listener = WakeListener(_sock_path(short_dir))
        try:
            assert listener.wait(0.05) is False
        finally:
            listener.close()

    def test_several_notices_are_drained_by_one_wait(self, short_dir: Path) -> None:
        listener = WakeListener(_sock_path(short_dir))
        try:
            sender = WakeSender(_sock_path(short_dir))
            for _ in range(5):
                sender.notify()
            assert listener.wait(1.0) is True
            assert listener.wait(0.05) is False
        finally:
            listener.close()

    def test_notifying_with_no_listener_does_not_raise(self, short_dir: Path) -> None:
        WakeSender(_sock_path(short_dir)).notify()

    def test_a_stale_socket_file_does_not_block_a_new_listener(self, short_dir: Path) -> None:
        path = _sock_path(short_dir)
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        stale.bind(str(path))
        stale.close()
        listener = WakeListener(path)
        try:
            WakeSender(path).notify()
            assert listener.wait(1.0) is True
        finally:
            listener.close()

    def test_a_listener_with_a_full_queue_is_not_taken_for_a_stale_socket(self, short_dir: Path) -> None:
        path = _sock_path(short_dir)
        owner = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        owner.bind(str(path))
        sender = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sender.setblocking(False)
        try:
            with pytest.raises(OSError):
                while True:
                    sender.sendto(b"1", str(path))
            before = os.stat(path).st_ino
            second = WakeListener(path)
            try:
                assert os.stat(path).st_ino == before
                assert second.wait(0.05) is False
            finally:
                second.close()
            assert path.exists()
        finally:
            sender.close()
            owner.close()

    def test_a_regular_file_at_the_socket_path_is_left_alone(self, short_dir: Path) -> None:
        path = _sock_path(short_dir)
        path.write_text("not a socket", encoding="utf-8")
        listener = WakeListener(path)
        try:
            assert path.read_text(encoding="utf-8") == "not a socket"
            assert listener.wait(0.05) is False
        finally:
            listener.close()
        assert path.read_text(encoding="utf-8") == "not a socket"

    def test_a_listener_that_cannot_bind_degrades_to_a_plain_wait(self, short_dir: Path) -> None:
        listener = WakeListener(short_dir / "no" / "such" / "dir" / "w.sock")
        started = time.monotonic()
        assert listener.wait(0.1) is False
        assert time.monotonic() - started >= 0.09


class _FakeWake:
    def __init__(self) -> None:
        self.waits: list[float] = []
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        return False


GATE_TIMEOUT_SEC = 5.0


class _GatedWake:
    """The worker blocks in wait() until the test releases it, so no interval has to elapse."""

    def __init__(self) -> None:
        self.idle = threading.Event()
        self.second_idle = threading.Event()
        self._gate = threading.Event()
        self._waits = 0
        self._open = False

    def wait(self, timeout: float) -> bool:
        self._waits += 1
        (self.idle if self._waits == 1 else self.second_idle).set()
        if self._open:
            return True
        self._gate.wait(GATE_TIMEOUT_SEC)
        self._gate.clear()
        return True

    def release_next_wait(self) -> None:
        self._gate.set()

    def release_all(self) -> None:
        self._open = True
        self._gate.set()


class TestWorkerIdleWait:
    def test_shutdown_closes_the_wake_listener(self, database: Any) -> None:
        worker, _queue, _client = make_worker(database=database)
        wake = _FakeWake()
        worker.listen_for_wake(wake)

        worker.shutdown()

        assert wake.closed

    def test_an_empty_queue_waits_on_the_wake_listener_instead_of_sleeping(self, database: Any) -> None:
        slept: list[float] = []
        worker, _queue, _client = make_worker(database=database, sleep=slept.append)
        wake = _FakeWake()
        worker.listen_for_wake(wake)
        halt = [False, False, True]
        worker.run_forever(lambda: halt.pop(0))
        assert len(wake.waits) == 2
        assert wake.waits[0] == worker._settings.queue_idle_sleep_sec
        assert worker._settings.queue_idle_sleep_sec not in slept

    def test_a_notice_lets_a_queued_job_be_taken_without_waiting_out_the_interval(self, database: Any) -> None:
        handler = FakeHandler()
        worker, queue, _client = make_worker(database=database, handler=handler)
        wake = _GatedWake()
        worker.listen_for_wake(wake)
        stop = threading.Event()
        thread = threading.Thread(target=worker.run_forever, args=(stop.is_set,), daemon=True)
        thread.start()
        assert wake.idle.wait(GATE_TIMEOUT_SEC)
        queue.enqueue(ctx("1.0"))
        wake.release_next_wait()
        assert wake.second_idle.wait(GATE_TIMEOUT_SEC)
        stop.set()
        wake.release_all()
        thread.join(GATE_TIMEOUT_SEC)
        assert [c.ts for c in handler.received] == ["1.0"]


class _SeenIdle:
    """The real listener, plus a flag that the claim loop has gone idle on it."""

    def __init__(self, listener: WakeListener) -> None:
        self._listener = listener
        self.idle = threading.Event()

    def wait(self, timeout: float) -> bool:
        self.idle.set()
        return self._listener.wait(timeout)


class TestWorkerWakesItselfOnCompletion:
    def test_a_follow_up_in_the_same_thread_starts_before_the_previous_done_mark(
        self, database: Any, short_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # An idle interval far past the gate: only a notice can start the follow-up in time.
        settings = RuntimeSettings(heartbeat_interval_sec=0.01, max_concurrent=2, queue_idle_sleep_sec=600.0)
        handler = BlockingHandler()
        worker, queue, client = make_worker(database=database, handler=handler, settings=settings)
        gate = threading.Event()
        real_add = client.reactions_add

        def held_add(channel: str, timestamp: str, name: str) -> None:
            if name == "white_check_mark":
                gate.wait(GATE_TIMEOUT_SEC)
            real_add(channel, timestamp, name)

        monkeypatch.setattr(client, "reactions_add", held_add)
        path = _sock_path(short_dir)
        listener = WakeListener(path)
        wake = _SeenIdle(listener)
        worker.listen_for_wake(wake, WakeSender(path).notify)
        queue.enqueue(ctx("1.0", thread="t1"))
        stop = threading.Event()
        loop = threading.Thread(target=worker.run_forever, args=(stop.is_set,), daemon=True)
        loop.start()
        try:
            assert handler.entered_event.wait(GATE_TIMEOUT_SEC)
            handler.entered_event.clear()
            queue.enqueue(ctx("2.0", thread="t1"))
            assert wake.idle.wait(GATE_TIMEOUT_SEC)

            handler.release()

            assert handler.entered_event.wait(GATE_TIMEOUT_SEC)
        finally:
            stop.set()
            gate.set()
            handler.release()
            WakeSender(path).notify()
            loop.join(GATE_TIMEOUT_SEC)
            listener.close()


class TestIngressNotifiesAfterStoring:
    def _service(self, enqueue: Any, notify: Any) -> Any:
        service = SimpleNamespace(
            _enqueue_attempts=1, _queue=SimpleNamespace(enqueue=enqueue), _clock=time.monotonic,
            _job_max_attempts=0, _warn_if_slow=lambda *a: None, _sleep=lambda s: None,
            _enqueue_retry_wait_sec=0.0, _on_stored=notify,
        )
        service._wake_worker = lambda stored: IngressService._wake_worker(cast(IngressService, service), stored)
        return service

    def test_a_stored_job_notifies_once(self) -> None:
        notified: list[int] = []
        service = self._service(lambda ctx, max_attempts: True, lambda: notified.append(1))
        assert IngressService._store(service, ctx("1.0")) is True
        assert notified == [1]

    def test_a_failed_store_does_not_notify(self) -> None:
        notified: list[int] = []

        def boom(ctx: Any, max_attempts: int) -> bool:
            raise RuntimeError("db")

        service = self._service(boom, lambda: notified.append(1))
        with pytest.raises(RuntimeError):
            IngressService._store(service, ctx("1.0"))
        assert notified == []

    def test_a_notify_failure_does_not_lose_the_stored_job(self) -> None:
        def broken() -> None:
            raise OSError("socket")

        service = self._service(lambda ctx, max_attempts: True, broken)
        assert IngressService._store(service, ctx("1.0")) is True
