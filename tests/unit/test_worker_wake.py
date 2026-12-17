from __future__ import annotations

import socket
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_worker import FakeHandler, ctx, make_worker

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

    def test_a_listener_that_cannot_bind_degrades_to_a_plain_wait(self, short_dir: Path) -> None:
        listener = WakeListener(short_dir / "no" / "such" / "dir" / "w.sock")
        started = time.monotonic()
        assert listener.wait(0.1) is False
        assert time.monotonic() - started >= 0.09


class _FakeWake:
    def __init__(self) -> None:
        self.waits: list[float] = []

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        return False


class TestWorkerIdleWait:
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

    def test_a_notice_lets_a_queued_job_be_taken_early(self, database: Any, short_dir: Path) -> None:
        settings = RuntimeSettings(heartbeat_interval_sec=0.01, queue_idle_sleep_sec=2.0)
        handler = FakeHandler()
        worker, queue, _client = make_worker(
            database=database, sleep=time.sleep, settings=settings, handler=handler,
        )
        listener = WakeListener(_sock_path(short_dir))
        worker.listen_for_wake(listener)
        stop = threading.Event()
        thread = threading.Thread(target=worker.run_forever, args=(stop.is_set,), daemon=True)
        thread.start()
        time.sleep(0.3)
        queued = time.monotonic()
        queue.enqueue(ctx("1.0"))
        WakeSender(_sock_path(short_dir)).notify()
        while not handler.received and time.monotonic() - queued < 3.0:
            time.sleep(0.01)
        took = time.monotonic() - queued
        stop.set()
        thread.join(5.0)
        listener.close()
        assert handler.received and took < 1.0


class TestIngressNotifiesAfterStoring:
    def _service(self, enqueue: Any, notify: Any) -> Any:
        service = SimpleNamespace(
            _enqueue_attempts=1, _queue=SimpleNamespace(enqueue=enqueue), _clock=time.monotonic,
            _job_max_attempts=0, _warn_if_slow=lambda *a: None, _sleep=lambda s: None,
            _enqueue_retry_wait_sec=0.0, _on_stored=notify,
        )
        service._wake_worker = lambda stored: IngressService._wake_worker(service, stored)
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
