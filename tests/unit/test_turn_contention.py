"""Concurrent-turn count and lock wait booked to a turn's audit row."""

from __future__ import annotations

import threading
from pathlib import Path
from types import TracebackType

from test_pipeline import build_pipeline, make_ctx, ok_response

from slack_cli_agent.core.session_turns import SessionTurnLocks
from slack_cli_agent.core.turn_contention import (
    LOCK_NAMES,
    RETRIEVAL_LOCK,
    SESSION_TURN_LOCK,
    InflightTurns,
    TimedLock,
    timed_acquire,
    turn_contention_fields,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class _SlowLock:
    """A lock whose acquire takes `wait` fake seconds."""

    def __init__(self, clock: _Clock, wait: float) -> None:
        self._clock, self._wait = clock, wait

    def __enter__(self) -> None:
        self._clock.now += self._wait

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        return None


class Test_Fields:
    def test_empty_outside_a_scope(self) -> None:
        assert turn_contention_fields() == {}
        with timed_acquire(SESSION_TURN_LOCK, threading.Lock()):
            pass
        assert turn_contention_fields() == {}

    def test_scope_records_waits_per_lock_and_total(self) -> None:
        clock = _Clock()
        with InflightTurns(clock).scope():
            with timed_acquire(SESSION_TURN_LOCK, _SlowLock(clock, 2.5)):
                pass
            with timed_acquire(RETRIEVAL_LOCK, _SlowLock(clock, 0.25)):
                pass
            with timed_acquire(RETRIEVAL_LOCK, _SlowLock(clock, 0.25)):
                pass
            fields = turn_contention_fields()
        assert fields["lock_wait_sec"] == 3.0
        assert fields["lock_wait_by_lock_sec"] == {SESSION_TURN_LOCK: 2.5, RETRIEVAL_LOCK: 0.5}
        assert set(fields["lock_wait_by_lock_sec"]) == set(LOCK_NAMES)

    def test_unwaited_locks_still_listed_as_zero(self) -> None:
        with InflightTurns(_Clock()).scope():
            fields = turn_contention_fields()
        assert fields["lock_wait_sec"] == 0.0
        assert fields["lock_wait_by_lock_sec"] == dict.fromkeys(LOCK_NAMES, 0.0)

    def test_scope_ends_with_the_turn(self) -> None:
        with InflightTurns(_Clock()).scope():
            pass
        assert turn_contention_fields() == {}

    def test_timed_lock_books_its_wait_and_still_excludes(self) -> None:
        clock = _Clock()
        lock = TimedLock(RETRIEVAL_LOCK)
        with InflightTurns(clock).scope():
            with lock:
                assert not lock._lock.acquire(blocking=False)
            assert lock._lock.acquire(blocking=False)
            lock._lock.release()
            assert turn_contention_fields()["lock_wait_by_lock_sec"][RETRIEVAL_LOCK] == 0.0


class Test_Concurrency:
    def test_counts_turns_already_inside_when_this_one_starts(self) -> None:
        inflight = InflightTurns(_Clock())
        seen: list[int] = []
        with inflight.scope():
            seen.append(turn_contention_fields()["concurrent_turns_at_start"])
            ready, release = threading.Event(), threading.Event()

            def other() -> None:
                with inflight.scope():
                    seen.append(turn_contention_fields()["concurrent_turns_at_start"])
                    ready.set()
                    release.wait(5)

            thread = threading.Thread(target=other)
            thread.start()
            assert ready.wait(5)
            release.set()
            thread.join(5)
        assert seen == [0, 1]
        with inflight.scope():
            assert turn_contention_fields()["concurrent_turns_at_start"] == 0

    def test_session_lock_books_wait_of_the_second_turn_on_one_session(self) -> None:
        locks = SessionTurnLocks()
        holding, release = threading.Event(), threading.Event()
        result: dict[str, object] = {}

        def first() -> None:
            with locks.turn("D1", "1.0", None):
                holding.set()
                release.wait(5)

        def second() -> None:
            with locks.turn("D1", "2.0", None):
                result.update(turn_contention_fields())

        t1 = threading.Thread(target=first)
        t1.start()
        assert holding.wait(5)
        t2 = threading.Thread(target=second)
        t2.start()
        release.set()
        t1.join(5)
        t2.join(5)
        assert result["concurrent_turns_at_start"] == 1
        assert isinstance(result["lock_wait_sec"], float)


class Test_AuditRow:
    def test_request_row_carries_contention_fields(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx())
        record = deps["audit"].records[-1]
        assert record["concurrent_turns_at_start"] == 0
        assert record["lock_wait_sec"] >= 0.0
        assert set(record["lock_wait_by_lock_sec"]) == set(LOCK_NAMES)
