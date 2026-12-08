"""Periodic executor: repeats the same job at a fixed interval.

With a bare `while` loop inside a function, how many rounds ran and when it reacts
to a stop request cannot be tested; a test that enters the loop never leaves it. The
loop is split into a class so one round and the stop condition are each testable.
"""

from __future__ import annotations

import threading
import time

from slack_cli_agent.core.periodic import PeriodicRunner


class TestPeriodicRunner실행:
    def test_중단될_때까지_작업을_되풀이한다(self) -> None:
        calls: list[int] = []
        runner: PeriodicRunner

        def task() -> None:
            calls.append(len(calls))
            if len(calls) == 3:
                runner.stop()

        runner = PeriodicRunner(task, interval_sec=0)
        runner.run_until_stopped()
        assert calls == [0, 1, 2]

    def test_시작_전에_중단하면_한_번도_실행되지_않는다(self) -> None:
        """Starting with a stop request already pending runs the job not at all.

        If one round ran first and the stop were checked after, a process that is shutting
        down would call the Slack API once more.
        """
        calls: list[int] = []
        runner = PeriodicRunner(lambda: calls.append(1), interval_sec=0)
        runner.stop()
        runner.run_until_stopped()
        assert calls == []

    def test_작업이_예외를_내도_반복이_멈추지_않는다(self) -> None:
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


class TestPeriodicRunner스레드:
    def test_start가_별도_스레드에서_돌고_stop으로_끝난다(self) -> None:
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

    def test_stop_후에는_스레드가_살아_있지_않다(self) -> None:
        runner = PeriodicRunner(lambda: None, interval_sec=0)
        runner.start()
        runner.stop()
        runner.join(timeout=5)
        assert not runner.is_running()

    def test_start를_두_번_불러도_스레드가_하나다(self) -> None:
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


class TestPeriodicRunner첫실행지연:
    """Some runners defer the first run after startup; the default is to run immediately."""

    def test_기본값은_지연이_없다(self) -> None:
        calls: list[int] = []
        runner: PeriodicRunner

        def task() -> None:
            calls.append(1)
            runner.stop()

        runner = PeriodicRunner(task, interval_sec=0)
        assert runner.initial_delay_sec == 0
        시작 = time.monotonic()
        runner.run_until_stopped()
        assert calls == [1]
        assert time.monotonic() - 시작 < 0.5

    def test_지연을_주면_첫_실행이_그만큼_미뤄진다(self) -> None:
        calls: list[int] = []
        runner: PeriodicRunner

        def task() -> None:
            calls.append(1)
            runner.stop()

        runner = PeriodicRunner(task, interval_sec=0, initial_delay_sec=0.2)
        시작 = time.monotonic()
        runner.run_until_stopped()
        경과 = time.monotonic() - 시작
        assert calls == [1]
        assert 경과 >= 0.15, f"첫 실행이 미뤄지지 않았다 (경과 {경과:.3f}초)"

    def test_지연_중에_중단하면_한_번도_실행되지_않는다(self) -> None:
        calls: list[int] = []
        runner = PeriodicRunner(lambda: calls.append(1), interval_sec=0, initial_delay_sec=30)
        runner.start()
        runner.stop()
        runner.join(timeout=5)
        assert calls == []
        assert not runner.is_running()
