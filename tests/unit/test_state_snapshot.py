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
    """시험용 값 제공자. 필드를 자유롭게 바꿔가며 빌더 동작을 본다."""

    def __init__(self) -> None:
        self.inflight = 0
        self.active: list[dict] = []
        self.queued: dict[str, int] = {}
        # None 은 이 프로세스가 소켓을 못 본다는 뜻이다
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
    """값을 모으는 도중 예외를 낸다."""

    def inflight_count(self) -> int:
        raise RuntimeError("값 조회 실패")


class TestStateSnapshotBuilder:
    def test_기본_필드가_모두_담긴다(self) -> None:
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

    def test_처리중인_요청_목록이_담긴다(self) -> None:
        source = FakeSource()
        source.active = [{"channel": "C1", "ts": "1.1", "elapsed_sec": 12.0}]
        builder = StateSnapshotBuilder(source, now=lambda: 1_100.0, pid=lambda: 1)
        snap = builder.build()
        assert snap["active"] == [{"channel": "C1", "ts": "1.1", "elapsed_sec": 12.0}]

    def test_처리중인_요청이_없으면_빈_목록이다(self) -> None:
        source = FakeSource()
        builder = StateSnapshotBuilder(source, now=lambda: 0.0, pid=lambda: 1)
        assert builder.build()["active"] == []

    def test_대기줄에서_빈_항목은_제외되고_합계가_계산된다(self) -> None:
        source = FakeSource()
        source.queued = {"T1": 3, "T2": 0, "T3": 2}
        builder = StateSnapshotBuilder(source, now=lambda: 0.0, pid=lambda: 1)
        snap = builder.build()
        assert snap["queued"] == {"T1": 3, "T3": 2}
        assert snap["queued_threads"] == 2
        assert snap["queued_total"] == 5

    def test_최근_3분_소켓_오류만_따로_집계된다(self) -> None:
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

    def test_watch_jobs가_None이면_그대로_담긴다(self) -> None:
        source = FakeSource()
        source.watch_jobs = None
        builder = StateSnapshotBuilder(source, now=lambda: 0.0, pid=lambda: 1)
        snap = builder.build()
        assert snap["watch_jobs"] is None

    def test_종료_중_상태가_반영된다(self) -> None:
        source = FakeSource()
        source.shutting_down = True
        builder = StateSnapshotBuilder(source, now=lambda: 0.0, pid=lambda: 1)
        snap = builder.build()
        assert snap["shutting_down"] is True


class TestStateSnapshotWriter:
    def test_파일에_json으로_기록된다(self, tmp_path) -> None:
        source = FakeSource()
        source.inflight = 1
        path = tmp_path / "state.json"
        writer = StateSnapshotWriter(path, StateSnapshotBuilder(source, now=lambda: 1.0, pid=lambda: 99))
        writer.write()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["inflight"] == 1
        assert data["pid"] == 99

    def test_임시_파일이_남지_않는다(self, tmp_path) -> None:
        source = FakeSource()
        path = tmp_path / "state.json"
        writer = StateSnapshotWriter(path, StateSnapshotBuilder(source))
        writer.write()
        leftovers = [p for p in tmp_path.iterdir() if p.name != "state.json"]
        assert leftovers == []

    def test_여러_번_써도_최신값으로_갈아_끼워진다(self, tmp_path) -> None:
        source = FakeSource()
        path = tmp_path / "state.json"
        writer = StateSnapshotWriter(path, StateSnapshotBuilder(source, now=lambda: 1.0, pid=lambda: 1))
        source.inflight = 1
        writer.write()
        source.inflight = 9
        writer.write()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["inflight"] == 9

    def test_값_수집_실패해도_예외가_밖으로_안_나간다(self, tmp_path) -> None:
        source = RaisingSource()
        path = tmp_path / "state.json"
        writer = StateSnapshotWriter(path, StateSnapshotBuilder(source))
        writer.write()  # 예외 없이 끝나야 한다
        assert not path.exists()

    def test_쓰기_실패해도_예외가_밖으로_안_나간다(self, tmp_path) -> None:
        source = FakeSource()
        # 존재하지 않는 디렉터리를 대상으로 지정해 쓰기 자체가 실패하게 만든다.
        path = tmp_path / "no-such-dir" / "state.json"
        writer = StateSnapshotWriter(path, StateSnapshotBuilder(source))
        writer.write()  # 예외 없이 끝나야 한다


class Test측정_불가와_0을_구분한다:
    """Without a socket in the snapshot-writing process the error count is None (unknown), not 0.

    The socket lives only in the receiver process while a worker writes the snapshot;
    0 would make "no errors" and "could not count" the same value.
    """

    def test_오류_이력이_None이면_건수도_None이다(self) -> None:
        source = FakeSource()
        source.socket_errors = None
        snapshot = StateSnapshotBuilder(source, now=lambda: 1_100.0).build()
        assert snapshot["socket_errors_3min"] is None
        assert snapshot["socket_errors_total"] is None

    def test_재연결_이력은_그대로_센다(self) -> None:
        """재연결은 접수기가 원장에 적어 워커도 셀 수 있다."""
        source = FakeSource()
        source.socket_errors = None
        source.socket_reconnects = [1_000.0, 1_050.0]
        snapshot = StateSnapshotBuilder(source, now=lambda: 1_100.0).build()
        assert snapshot["socket_reconnects_total"] == 2
        assert snapshot["socket_reconnects_3min"] == 2
