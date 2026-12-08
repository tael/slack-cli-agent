"""Catch-up retry state survives a restart, so the alert clock is not reset."""

from __future__ import annotations

from pathlib import Path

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
