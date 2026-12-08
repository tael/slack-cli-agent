"""core.lifecycle unit tests; signal.signal and time.sleep are injected fakes, never real."""

from __future__ import annotations

import pytest

from slack_cli_agent.core.lifecycle import (
    GracefulShutdown,
    InflightCounter,
    InflightRegistry,
)


class TestInflightCounter:
    def test_start_value_is_0(self):
        counter = InflightCounter()
        assert counter.count == 0

    def test_enter_increments_and_leave_decrements(self):
        counter = InflightCounter()
        counter.enter()
        counter.enter()
        assert counter.count == 2
        counter.leave()
        assert counter.count == 1

    def test_work_context_increments_on_entry_and_decrements_on_exit(self):
        counter = InflightCounter()
        with counter.work():
            assert counter.count == 1
        assert counter.count == 0

    def test_work_context_decrements_even_on_exception(self):
        counter = InflightCounter()
        with pytest.raises(ValueError), counter.work():
            assert counter.count == 1
            raise ValueError("작업 중 예외")
        assert counter.count == 0


class TestInflightRegistry:
    def test_start_value_is_empty_list(self):
        reg = InflightRegistry()
        assert reg.snapshot(now=100.0) == []

    def test_entered_request_included_with_elapsed_time(self):
        reg = InflightRegistry()
        reg.enter("C1", "1.1", now=100.0)
        rows = reg.snapshot(now=142.0)
        assert rows == [{"channel": "C1", "ts": "1.1", "elapsed_sec": 42.0}]

    def test_leave_removes_it_from_the_list(self):
        reg = InflightRegistry()
        reg.enter("C1", "1.1", now=100.0)
        reg.leave("C1", "1.1")
        assert reg.snapshot(now=200.0) == []

    def test_track_context_adds_on_entry_and_removes_on_exit(self):
        reg = InflightRegistry()
        with reg.track("C1", "1.1", now=100.0):
            assert reg.snapshot(now=100.0) == [
                {"channel": "C1", "ts": "1.1", "elapsed_sec": 0.0}
            ]
        assert reg.snapshot(now=100.0) == []

    def test_track_context_removes_even_on_exception(self):
        reg = InflightRegistry()
        with pytest.raises(ValueError), reg.track("C1", "1.1", now=100.0):
            raise ValueError("처리 중 예외")
        assert reg.snapshot(now=100.0) == []

    def test_oldest_request_comes_out_first(self):
        reg = InflightRegistry()
        reg.enter("C1", "1.1", now=100.0)
        reg.enter("C2", "2.2", now=130.0)
        rows = reg.snapshot(now=140.0)
        assert [r["channel"] for r in rows] == ["C1", "C2"]
        assert rows[0]["elapsed_sec"] == 40.0
        assert rows[1]["elapsed_sec"] == 10.0


class TestGracefulShutdown:
    def test_without_standby_requests_calls_the_done_callback_immediately(self):
        counter = InflightCounter()
        completed = []
        shutdown = GracefulShutdown(
            counter,
            grace_sec=5,
            sleep_fn=lambda sec: None,
            on_shutdown_complete=lambda: completed.append(True),
        )
        shutdown.trigger()
        assert completed == [True]
        assert shutdown.is_shutting_down is True

    def test_an_in_progress_request_finishing_during_standby_is_waited_for_then_shut_down(self):
        counter = InflightCounter()
        counter.enter()
        counter.enter()
        sleep_calls = []

        def fake_sleep(sec):
            sleep_calls.append(sec)
            # Assume one waiter finishes on the 2nd wait and one on the 4th.
            if len(sleep_calls) == 2:
                counter.leave()
            if len(sleep_calls) == 4:
                counter.leave()

        completed = []
        shutdown = GracefulShutdown(
            counter,
            grace_sec=10,
            sleep_fn=fake_sleep,
            poll_interval_sec=0.5,
            on_shutdown_complete=lambda: completed.append(True),
        )
        shutdown.trigger()
        assert counter.count == 0
        assert completed == [True]
        assert len(sleep_calls) == 4

    def test_exceeding_the_standby_upper_bound_gives_the_remaining_count_to_the_timeout_callback(self):
        counter = InflightCounter()
        counter.enter()
        timed_out = []
        shutdown = GracefulShutdown(
            counter,
            grace_sec=1.0,
            sleep_fn=lambda sec: None,
            poll_interval_sec=0.5,
            on_shutdown_timeout=lambda left: timed_out.append(left),
        )
        shutdown.trigger()
        assert timed_out == [1]
        assert counter.count == 1

    def test_does_not_use_actual_time_sleep(self, monkeypatch):
        import time as time_module

        def boom(sec):
            raise AssertionError("실제 time.sleep 이 호출됐다")

        monkeypatch.setattr(time_module, "sleep", boom)
        counter = InflightCounter()
        counter.enter()
        shutdown = GracefulShutdown(
            counter,
            grace_sec=1.0,
            sleep_fn=lambda sec: counter.leave(),
            poll_interval_sec=0.5,
        )
        shutdown.trigger()
        assert counter.count == 0

    def test_the_second_trigger_is_ignored(self):
        counter = InflightCounter()
        starts = []
        shutdown = GracefulShutdown(
            counter,
            grace_sec=5,
            sleep_fn=lambda sec: None,
            on_shutdown_start=lambda inflight: starts.append(inflight),
        )
        shutdown.trigger()
        shutdown.trigger()
        assert starts == [0]

    def test_trigger_start_gives_the_in_progress_count_to_the_start_callback(self):
        counter = InflightCounter()
        counter.enter()
        starts = []
        shutdown = GracefulShutdown(
            counter,
            grace_sec=5,
            sleep_fn=lambda sec: counter.leave(),
            on_shutdown_start=lambda inflight: starts.append(inflight),
        )
        shutdown.trigger()
        assert starts == [1]

    def test_register_hooks_signals_with_the_injected_registration_function(self):
        registered = {}

        def fake_register(sig, handler):
            registered[sig] = handler

        shutdown = GracefulShutdown(
            InflightCounter(),
            grace_sec=5,
            sleep_fn=lambda sec: None,
            signal_register=fake_register,
        )
        shutdown.register(signals=(15, 2))
        assert set(registered.keys()) == {15, 2}

        registered[15](15, None)
        assert shutdown.is_shutting_down is True

    def test_register_must_be_injected_so_it_does_not_default_to_the_real_signal_signal(self):
        # signal_register defaults to signal.signal; inject it so real process signals are untouched.
        calls = []
        shutdown = GracefulShutdown(
            InflightCounter(),
            grace_sec=5,
            sleep_fn=lambda sec: None,
            signal_register=lambda sig, handler: calls.append(sig),
        )
        shutdown.register(signals=(15,))
        assert calls == [15]

    def test_exit_fn_called_after_exit_when_given(self):
        exits = []
        shutdown = GracefulShutdown(
            InflightCounter(),
            grace_sec=5,
            sleep_fn=lambda sec: None,
            exit_fn=lambda: exits.append(True),
        )
        shutdown.trigger()
        assert exits == [True]

    def test_ends_without_exception_even_without_exit_fn(self):
        shutdown = GracefulShutdown(
            InflightCounter(),
            grace_sec=5,
            sleep_fn=lambda sec: None,
        )
        shutdown.trigger()
        assert shutdown.is_shutting_down is True
