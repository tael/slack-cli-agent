from __future__ import annotations

from typing import Any

from slack_cli_agent.core.lifecycle import InflightCounter, InflightRegistry
from slack_cli_agent.observability.app_snapshot import ApplicationSnapshotSource


class FakeQueue:
    def __init__(self, pending: int = 0) -> None:
        self._pending = pending

    def counts(self) -> dict[str, int]:
        return {"queued": self._pending, "completed": 99}


class FakeSocketWatch:
    def error_timestamps(self) -> tuple[float, ...]:
        return (1.0, 2.0)

    def reconnect_timestamps(self) -> tuple[float, ...]:
        return (3.0,)


class FakeWatchJobs:
    def __init__(self, count: int | None = 4) -> None:
        self._count = count

    def open_count(self) -> int:
        if self._count is None:
            raise RuntimeError("조회 실패")
        return self._count


def make_source(**overrides):
    kwargs: dict[str, Any] = {
        "inflight": InflightCounter(),
        "queue": FakeQueue(3),
        "socket_watch": FakeSocketWatch(),
        "watch_jobs": FakeWatchJobs(),
        "is_shutting_down": lambda: False,
        "started_at": 500.0,
    }
    kwargs.update(overrides)
    return ApplicationSnapshotSource(**kwargs)


class TestApplicationSnapshotSource:
    def test_the_in_progress_count_is_read_from_the_counter(self) -> None:
        inflight = InflightCounter()
        inflight.enter()
        assert make_source(inflight=inflight).inflight_count() == 1

    def test_reads_the_standby_count_from_the_per_queue_state_ledger(self) -> None:
        assert make_source().queued_threads() == {"queued": 3}

    def test_passes_socket_history_as_is(self) -> None:
        source = make_source()
        assert source.socket_error_timestamps() == (1.0, 2.0)
        assert source.socket_reconnect_timestamps() == (3.0,)

    def test_reads_in_progress_requests_from_the_registry(self) -> None:
        active = InflightRegistry()
        active.enter("C1", "1.1", now=100.0)
        source = make_source(active=active)
        assert source.active_events(now=130.0) == [
            {"channel": "C1", "ts": "1.1", "elapsed_sec": 30.0}
        ]

    def test_without_a_registry_it_is_an_empty_list(self) -> None:
        assert make_source().active_events(now=0.0) == []

    def test_reads_the_watch_job_count(self) -> None:
        assert make_source().watch_job_count() == 4

    def test_failed_watch_job_lookup_is_none(self) -> None:
        assert make_source(watch_jobs=FakeWatchJobs(None)).watch_job_count() is None

    def test_the_shutdown_flag_and_start_clock_time_are_passed(self) -> None:
        source = make_source(is_shutting_down=lambda: True)
        assert source.is_shutting_down() is True
        assert source.started_at() == 500.0

    def test_catchup_standby_is_not_counted_yet(self) -> None:
        """Catch-up is handled on receipt, so there is no queue. The field stays in the contract at 0 rather than
        inventing a value.
        """
        assert make_source().catchup_pending_count() == 0


class TestProcessWithoutSocket:
    """The snapshot is written by the worker, but the socket exists only in the ingress process."""

    def test_without_a_watcher_the_error_history_is_none(self) -> None:
        source = make_source(socket_watch=None)
        assert source.socket_error_timestamps() is None

    def test_reconnection_reads_from_ledger(self) -> None:
        class FakeLedger:
            def reconnect_timestamps(self) -> tuple[float, ...]:
                return (10.0, 20.0)

        source = make_source(socket_watch=None, connection_epochs=FakeLedger())
        assert source.socket_reconnect_timestamps() == (10.0, 20.0)

    def test_snapshot_goes_out_even_if_ledger_lookup_fails(self) -> None:
        class RaisingLedger:
            def reconnect_timestamps(self) -> tuple[float, ...]:
                raise RuntimeError("조회 실패")

        source = make_source(socket_watch=None, connection_epochs=RaisingLedger())
        assert source.socket_reconnect_timestamps() == ()
