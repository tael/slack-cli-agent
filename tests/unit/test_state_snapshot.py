"""State snapshot writing tests.

In-memory values (queue, socket error history, catchup wait) are written to a file
for outside viewing; the value provider is injected behind `SnapshotSource`.
"""

from __future__ import annotations

import json

from slack_cli_agent.observability.state_snapshot import (
    StateSnapshotBuilder,
    StateSnapshotWriter,
)


class FakeSource:

    def __init__(self) -> None:
        self.inflight = 0
        self.active: list[dict] = []
        self.queued: dict[str, int] = {}
        # None means this process cannot see the socket.
        self.socket_errors: list[float] | None = []
        self.socket_reconnects: list[float] = []
        self.catchup_pending = 0
        self.watch_jobs: int | None = 0
        self.shutting_down = False
        self._started_at = 1_000.0

    def inflight_count(self) -> int:
        return self.inflight

    def active_events(self, now: float):
        return list(self.active)

    def queued_threads(self):
        return dict(self.queued)

    def socket_error_timestamps(self):
        return None if self.socket_errors is None else list(self.socket_errors)

    def socket_reconnect_timestamps(self):
        return list(self.socket_reconnects)

    def catchup_pending_count(self) -> int:
        return self.catchup_pending

    def watch_job_count(self):
        return self.watch_jobs

    def is_shutting_down(self) -> bool:
        return self.shutting_down

    def started_at(self) -> float:
        return self._started_at


class RaisingSource(FakeSource):

    def inflight_count(self) -> int:
        raise RuntimeError("값 조회 실패")


class TestStateSnapshotBuilder:
    def test_all_default_fields_are_included(self) -> None:
        source = FakeSource()
        source.inflight = 2
        source.catchup_pending = 5
        source.watch_jobs = 7
        builder = StateSnapshotBuilder(source, now=lambda: 1_100.0, pid=lambda: 4321)
        snap = builder.build()
        assert snap["pid"] == 4321
        assert snap["written_at"] == 1_100.0
        assert snap["started_at"] == 1_000.0
        assert snap["uptime_sec"] == 100.0
        assert snap["inflight"] == 2
        assert snap["catchup_pending"] == 5
        assert snap["watch_jobs"] == 7
        assert snap["shutting_down"] is False

    def test_list_of_in_progress_requests_is_included(self) -> None:
        source = FakeSource()
        source.active = [{"channel": "C1", "ts": "1.1", "elapsed_sec": 12.0}]
        builder = StateSnapshotBuilder(source, now=lambda: 1_100.0, pid=lambda: 1)
        snap = builder.build()
        assert snap["active"] == [{"channel": "C1", "ts": "1.1", "elapsed_sec": 12.0}]

    def test_no_in_progress_requests_gives_empty_list(self) -> None:
        source = FakeSource()
        builder = StateSnapshotBuilder(source, now=lambda: 0.0, pid=lambda: 1)
        assert builder.build()["active"] == []

    def test_blank_items_are_excluded_from_the_waiting_line_and_the_total_is_computed(self) -> None:
        source = FakeSource()
        source.queued = {"T1": 3, "T2": 0, "T3": 2}
        builder = StateSnapshotBuilder(source, now=lambda: 0.0, pid=lambda: 1)
        snap = builder.build()
        assert snap["queued"] == {"T1": 3, "T3": 2}
        assert snap["queued_threads"] == 2
        assert snap["queued_total"] == 5

    def test_only_socket_errors_of_last_3_minutes_are_aggregated_separately(self) -> None:
        source = FakeSource()
        now = 1_000.0
        source.socket_errors = [now - 500, now - 100, now - 10]
        source.socket_reconnects = [now - 400, now - 5]
        builder = StateSnapshotBuilder(source, now=lambda: now, pid=lambda: 1)
        snap = builder.build()
        assert snap["socket_errors_total"] == 3
        assert snap["socket_errors_3min"] == 2
        assert snap["socket_reconnects_total"] == 2
        assert snap["socket_reconnects_3min"] == 1

    def test_watch_jobs_none_is_carried_as_is(self) -> None:
        source = FakeSource()
        source.watch_jobs = None
        builder = StateSnapshotBuilder(source, now=lambda: 0.0, pid=lambda: 1)
        snap = builder.build()
        assert snap["watch_jobs"] is None

    def test_the_shutting_down_state_is_reflected(self) -> None:
        source = FakeSource()
        source.shutting_down = True
        builder = StateSnapshotBuilder(source, now=lambda: 0.0, pid=lambda: 1)
        snap = builder.build()
        assert snap["shutting_down"] is True


class TestStateSnapshotWriter:
    def test_recorded_as_json_in_file(self, tmp_path) -> None:
        source = FakeSource()
        source.inflight = 1
        path = tmp_path / "state.json"
        writer = StateSnapshotWriter(path, StateSnapshotBuilder(source, now=lambda: 1.0, pid=lambda: 99))
        writer.write()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["inflight"] == 1
        assert data["pid"] == 99

    def test_no_temporary_file_remains(self, tmp_path) -> None:
        source = FakeSource()
        path = tmp_path / "state.json"
        writer = StateSnapshotWriter(path, StateSnapshotBuilder(source))
        writer.write()
        leftovers = [p for p in tmp_path.iterdir() if p.name != "state.json"]
        assert leftovers == []

    def test_writing_many_times_swaps_in_latest_value(self, tmp_path) -> None:
        source = FakeSource()
        path = tmp_path / "state.json"
        writer = StateSnapshotWriter(path, StateSnapshotBuilder(source, now=lambda: 1.0, pid=lambda: 1))
        source.inflight = 1
        writer.write()
        source.inflight = 9
        writer.write()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["inflight"] == 9

    def test_value_collection_failure_does_not_raise_an_exception_outward(self, tmp_path) -> None:
        source = RaisingSource()
        path = tmp_path / "state.json"
        writer = StateSnapshotWriter(path, StateSnapshotBuilder(source))
        writer.write()
        assert not path.exists()

    def test_write_failure_does_not_leak_exception_outside(self, tmp_path) -> None:
        source = FakeSource()
        # Point at a nonexistent directory so the write itself fails.
        path = tmp_path / "no-such-dir" / "state.json"
        writer = StateSnapshotWriter(path, StateSnapshotBuilder(source))
        writer.write()
        assert not path.parent.exists()


class TestDistinguishesUnmeasurableFromZero:
    """Without a socket in the snapshot-writing process the error count is None (unknown), not 0.

    The socket lives only in the receiver process while a worker writes the snapshot;
    0 would make "no errors" and "could not count" the same value.
    """

    def test_error_history_none_means_count_is_none_too(self) -> None:
        source = FakeSource()
        source.socket_errors = None
        snapshot = StateSnapshotBuilder(source, now=lambda: 1_100.0).build()
        assert snapshot["socket_errors_3min"] is None
        assert snapshot["socket_errors_total"] is None

    def test_reconnection_history_is_counted_as_is(self) -> None:
        """The ingress records reconnects in the ledger so the worker can count them too."""
        source = FakeSource()
        source.socket_errors = None
        source.socket_reconnects = [1_000.0, 1_050.0]
        snapshot = StateSnapshotBuilder(source, now=lambda: 1_100.0).build()
        assert snapshot["socket_reconnects_total"] == 2
        assert snapshot["socket_reconnects_3min"] == 2
