"""A failed enqueue must leave the watches it would have closed still open."""

from __future__ import annotations

import sqlite3

import pytest

from slack_cli_agent.reliability.watchjobs import WatchJobQueue
from slack_cli_agent.storage.database import Database


def _reject_inserts(database: Database) -> None:
    database.connect().execute(
        "CREATE TRIGGER reject_watch_insert BEFORE INSERT ON watch_jobs "
        "BEGIN SELECT RAISE(ABORT, 'insert rejected'); END"
    )


def _open_watches(database: Database) -> list[str]:
    rows = database.connect().execute(
        "SELECT msg_ts FROM watch_jobs WHERE done = 0 ORDER BY id"
    ).fetchall()
    return [row["msg_ts"] for row in rows]


def test_failed_replacement_keeps_the_existing_watch(database: Database) -> None:
    queue = WatchJobQueue(database)
    queue.enqueue("C1", "T1", "daily_settlement_dag 완료 확인", msg_ts="1.1", run_id="r1")
    _reject_inserts(database)

    with pytest.raises(sqlite3.IntegrityError):
        queue.enqueue("C1", "T1", "daily_settlement_dag 성공 확인", msg_ts="1.2", run_id="r2")

    assert _open_watches(database) == ["1.1"]


def test_failed_merge_keeps_every_existing_watch(database: Database) -> None:
    queue = WatchJobQueue(database)
    queue.enqueue("C1", "T1", "daily_settlement_dag 완료 확인", msg_ts="1.1")
    queue.enqueue("C1", "T1", "hourly_invoice_export 완료 확인", msg_ts="1.2")
    _reject_inserts(database)

    with pytest.raises(sqlite3.IntegrityError):
        queue.enqueue("C1", "T1", "알림 도착 확인", msg_ts="1.3")

    assert _open_watches(database) == ["1.1", "1.2"]


def test_queue_accepts_watches_again_after_a_failed_enqueue(database: Database) -> None:
    queue = WatchJobQueue(database)
    queue.enqueue("C1", "T1", "배포 결과 확인", msg_ts="1.1")
    _reject_inserts(database)
    with pytest.raises(sqlite3.IntegrityError):
        queue.enqueue("C1", "T1", "알림 도착 확인", msg_ts="1.2")
    database.connect().execute("DROP TRIGGER reject_watch_insert")

    queue.enqueue("C1", "T1", "알림 도착 확인", msg_ts="1.2")

    assert _open_watches(database) == ["1.2"]
