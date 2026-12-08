"""Periodic executor: repeats the same job at a fixed interval.

With a bare `while` loop inside a function, how many rounds ran and when it reacts
to a stop request cannot be tested; a test that enters the loop never leaves it. The
loop is split into a class so one round and the stop condition are each testable.
"""

from __future__ import annotations

import threading
import time

from slack_cli_agent.core.periodic import PeriodicRunner


class TestPeriodicRunnerExecution:
    def test_the_job_repeats_until_interrupted(self) -> None:
        calls: list[int] = []
        runner: PeriodicRunner

        def task() -> None:
            calls.append(len(calls))
            if len(calls) == 3:
                runner.stop()

        runner = PeriodicRunner(task, interval_sec=0)
        runner.run_until_stopped()
        assert calls == [0, 1, 2]

    def test_interruption_before_start_means_never_executed(self) -> None:
        """Starting with a stop request already pending runs the job not at all.

        If one round ran first and the stop were checked after, a process that is shutting
        down would call the Slack API once more.
        """
        calls: list[int] = []
        runner = PeriodicRunner(lambda: calls.append(1), interval_sec=0)
        runner.stop()
        runner.run_until_stopped()
        assert calls == []

    def test_repetition_does_not_stop_even_if_job_raises_exception(self) -> None:
        """One round's failure does not block later rounds.

        Slack lookups fail transiently. If that one failure ended the loop, the roster
        would never be refreshed again while the process lives.
        """
        calls: list[int] = []
        runner: PeriodicRunner

        def task() -> None:
            calls.append(len(calls))
            if len(calls) == 3:
                runner.stop()
                return
            raise RuntimeError("일시 실패")

        runner = PeriodicRunner(task, interval_sec=0)
        runner.run_until_stopped()
        assert calls == [0, 1, 2]


class TestPeriodicRunnerThread:
    def test_start_runs_in_a_separate_thread_and_ends_with_stop(self) -> None:
        done = threading.Event()
        calls: list[int] = []

        def task() -> None:
            calls.append(1)
            done.set()

        runner = PeriodicRunner(task, interval_sec=0)
        runner.start()
        try:
            assert done.wait(timeout=5), "주기 실행기가 5초 안에 작업을 한 번도 실행하지 않았다"
        finally:
            runner.stop()
            runner.join(timeout=5)
        assert calls

    def test_after_stop_the_thread_is_not_alive(self) -> None:
        runner = PeriodicRunner(lambda: None, interval_sec=0)
        runner.start()
        runner.stop()
        runner.join(timeout=5)
        assert not runner.is_running()

    def test_calling_start_twice_leaves_one_thread(self) -> None:
        """Prevents duplicate startup. With two threads, both write the same file at once."""
        runner = PeriodicRunner(lambda: None, interval_sec=0)
        runner.start()
        first = runner.thread
        runner.start()
        try:
            assert runner.thread is first
        finally:
            runner.stop()
            runner.join(timeout=5)


class TestPeriodicRunnerFirstRunDelay:
    """Some runners defer the first run after startup; the default is to run immediately."""

    def test_default_value_has_no_delay(self) -> None:
        calls: list[int] = []
        runner: PeriodicRunner

        def task() -> None:
            calls.append(1)
            runner.stop()

        runner = PeriodicRunner(task, interval_sec=0)
        assert runner.initial_delay_sec == 0
        start = time.monotonic()
        runner.run_until_stopped()
        assert calls == [1]
        assert time.monotonic() - start < 0.5

    def test_giving_a_delay_postpones_the_first_execution_by_that_much(self) -> None:
        calls: list[int] = []
        runner: PeriodicRunner

        def task() -> None:
            calls.append(1)
            runner.stop()

        runner = PeriodicRunner(task, interval_sec=0, initial_delay_sec=0.2)
        start = time.monotonic()
        runner.run_until_stopped()
        elapsed = time.monotonic() - start
        assert calls == [1]
        assert elapsed >= 0.15, f"첫 실행이 미뤄지지 않았다 (경과 {elapsed:.3f}초)"

    def test_interrupting_during_the_delay_means_it_never_executes(self) -> None:
        calls: list[int] = []
        runner = PeriodicRunner(lambda: calls.append(1), interval_sec=0, initial_delay_sec=30)
        runner.start()
        runner.stop()
        runner.join(timeout=5)
        assert calls == []
        assert not runner.is_running()
