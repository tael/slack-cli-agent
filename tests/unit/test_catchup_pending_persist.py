"""Catch-up retry state survives a restart, so the alert clock is not reset."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from identity_support import fake_identity
from test_reliability import FakeHistoryReader

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.observability.notices import NoticeCatalog
from slack_cli_agent.reliability.catchup import CATCHUP_ALERT_AFTER_SEC, CatchupService
from slack_cli_agent.reliability.pending_store import SqlitePendingChannelStore
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.storage.database import Database


def _service(history: FakeHistoryReader, db: Database, now: float) -> CatchupService:
    return CatchupService(
        history=history,
        gate=ResponseGate(),
        notices=NoticeCatalog(),
        settings=RuntimeSettings(),
        identity=fake_identity(user_id="U_BOT", bot_id="B123"),
        now=lambda: now,
        started_at=0.0,
        pending_store=SqlitePendingChannelStore(db),
    )


def test_first_failure_time_continues_to_notify_even_after_restart(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    history = FakeHistoryReader(history={"C1": None})
    first = 1000.0
    _service(history, db, first).sweep(["C1"], window=3600)

    restarted = _service(history, db, first + CATCHUP_ALERT_AFTER_SEC + 1)
    statuses = restarted.retry_pending()

    assert [(s.channel, s.alert) for s in statuses] == [("C1", True)]
    assert statuses[0].stuck_sec == CATCHUP_ALERT_AFTER_SEC + 1


def test_interval_chosen_by_attempt_count_even_after_restart(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    history = FakeHistoryReader(history={"C1": None})
    service = _service(history, db, 1000.0)
    service.sweep(["C1"], window=3600)
    service.sweep(["C1"], window=3600)

    restarted = _service(history, db, 1000.0 + 31)

    # The second attempt waits 60s, so 31s after the first failure is not due.
    assert restarted.retry_pending() == []


def test_once_reclaimed_it_is_not_a_retry_target_after_restart(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    history = FakeHistoryReader(history={"C1": None})
    _service(history, db, 1000.0).sweep(["C1"], window=3600)
    history.history["C1"] = []
    _service(history, db, 1000.0 + 31).retry_pending()

    history.history["C1"] = None
    restarted = _service(history, db, 1000.0 + CATCHUP_ALERT_AFTER_SEC + 1)

    assert restarted.retry_pending() == []


def test_channel_already_notified_is_not_notified_again_after_restart(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    history = FakeHistoryReader(history={"C1": None})
    _service(history, db, 1000.0).sweep(["C1"], window=3600)
    _service(history, db, 1000.0 + CATCHUP_ALERT_AFTER_SEC).retry_pending()

    restarted = _service(history, db, 1000.0 + CATCHUP_ALERT_AFTER_SEC + 600)

    assert restarted.retry_pending() == []


def test_finishing_the_whole_check_also_clears_the_stored_standby(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    history = FakeHistoryReader(history={"C1": None, "C2": None})
    _service(history, db, 1000.0).sweep(["C1", "C2"], window=3600)
    history.history = {"C1": [], "C2": []}
    _service(history, db, 1000.0).sweep(["C1", "C2"], window=3600)

    history.history = {"C1": None, "C2": None}
    restarted = _service(history, db, 1000.0 + CATCHUP_ALERT_AFTER_SEC + 1)

    assert restarted.retry_pending() == []


class _FailingOn(FakeHistoryReader):
    def read_history(self, channel: str, oldest: float, limit: int) -> Any:
        if channel == "C2":
            raise RuntimeError("boom")
        return super().read_history(channel, oldest, limit)


def test_one_channel_failing_keeps_other_channels_result_and_stays_pending(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    history = _FailingOn(history={"C1": None, "C2": None})
    _service(history, db, 1000.0).sweep(["C1", "C2"], window=3600)
    history.history["C1"] = [
        {"ts": "500.0", "user": "U1", "text": "<@U_BOT> hi"},
    ]
    service = _service(history, db, 1031.0)

    statuses = service.retry_pending()

    assert [m.ts for s in statuses if s.channel == "C1" for m in s.missed] == ["500.0"]
    assert "C2" in service._pending
    assert "C1" not in service._pending


def test_interval_counts_from_last_check_and_survives_restart(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    history = FakeHistoryReader(history={"C1": None})
    _service(history, db, 1000.0).sweep(["C1"], window=3600)
    _service(history, db, 1030.0).retry_pending()  # tries 2: next wait is 60s from 1030

    assert _service(history, db, 1089.0).retry_pending() == []
    _service(history, db, 1090.0).retry_pending()  # tries 3: next wait is 120s from 1090

    assert _service(history, db, 1209.0).retry_pending() == []
    restarted = _service(history, db, 1210.0)
    restarted.retry_pending()
    assert restarted._pending["C1"][1:3] == (4, 1210.0)


def test_existing_table_without_last_check_column_is_upgraded(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    db.connect().execute(
        "CREATE TABLE catchup_pending (channel TEXT PRIMARY KEY, first_failure REAL NOT NULL, tries INTEGER NOT NULL)"
    )
    db.connect().execute("INSERT INTO catchup_pending VALUES ('C1', 1000.0, 2)")

    assert SqlitePendingChannelStore(db).load() == {"C1": (1000.0, 2, 0.0, 0.0)}


def test_retry_after_restart_reads_from_the_original_start(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    history = FakeHistoryReader(history={"C1": None})
    _service(history, db, 100000.0).sweep(["C1"], window=10800)
    history.history["C1"] = [{"ts": "91000.0", "user": "U1", "text": "<@U_BOT> 질문"}]

    statuses = _service(history, db, 100031.0).retry_pending()

    assert [m.ts for s in statuses for m in s.missed] == ["91000.0"]
    assert SqlitePendingChannelStore(db).load() == {}


def test_repeated_failures_keep_the_earliest_start_within_the_cap(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    history = FakeHistoryReader(history={"C1": None})
    service = _service(history, db, 100000.0)
    service.sweep(["C1"], window=10800)
    service.sweep(["C1"], window=3600)

    assert SqlitePendingChannelStore(db).load()["C1"][3] == 100000.0 - 10800

    long_gap = _service(history, db, 100000.0 + 40 * 86400)
    assert long_gap._retry_window(100000.0 + 40 * 86400, 100000.0 - 10800) == RuntimeSettings().catchup_max_window_sec
