from __future__ import annotations

import threading

import thread_support


def test_threads_a_test_left_running_are_joined_before_connections_close() -> None:
    before = set(threading.enumerate())
    release = threading.Event()
    finished = threading.Event()

    def work() -> None:
        release.wait(timeout=5)
        finished.set()

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    release.set()
    assert thread_support.join_threads_started_by_test(before) is True
    assert not thread.is_alive()
    assert finished.is_set()


def test_threads_that_existed_before_the_test_are_left_alone() -> None:
    release = threading.Event()
    thread = threading.Thread(target=lambda: release.wait(timeout=5), daemon=True)
    thread.start()
    try:
        thread_support.join_threads_started_by_test(set(threading.enumerate()))
        assert thread.is_alive()
    finally:
        release.set()
        thread.join(timeout=5)


def test_a_thread_still_running_at_the_bound_is_reported(monkeypatch) -> None:
    monkeypatch.setattr(thread_support, "THREAD_DRAIN_SEC", 0.0)
    before = set(threading.enumerate())
    release = threading.Event()
    thread = threading.Thread(target=lambda: release.wait(timeout=5), daemon=True)
    thread.start()
    try:
        assert thread_support.join_threads_started_by_test(before) is False
    finally:
        release.set()
        thread.join(timeout=5)
