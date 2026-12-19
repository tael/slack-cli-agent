from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.storage.database import Database
from slack_cli_agent.storage.repository import SqliteRepository
from slack_cli_agent.storage.schema import SCHEMA_VERSION


def table_names(db: Database) -> set[str]:
    rows = db.connect().execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    return {row["name"] for row in rows}


class TestMigration:
    def test_newer_schema_than_code_leaves_warning(self, tmp_path: Path, caplog) -> None:
        """Old code can run on a newer schema; do not block it, but log it."""
        path = tmp_path / "state.db"
        db = Database(path)
        db.migrate()
        db.connect().execute(f"PRAGMA user_version={SCHEMA_VERSION + 3}")
        with caplog.at_level("WARNING"):
            assert Database(path).migrate() == SCHEMA_VERSION + 3
        assert [r for r in caplog.records if str(SCHEMA_VERSION + 3) in r.getMessage()]

    def test_same_version_does_not_warn(self, tmp_path: Path, caplog) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        with caplog.at_level("WARNING"):
            db.migrate()
        assert not caplog.records

    def test_new_db_is_created_at_latest_version(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        assert db.migrate() == SCHEMA_VERSION
        assert {"jobs", "sessions", "audit", "reviews", "watch_jobs"} <= table_names(db)

    def test_does_not_fail_even_when_applied_twice(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        assert db.migrate() == SCHEMA_VERSION

    def test_the_applied_version_remains_in_the_file(self, tmp_path: Path) -> None:
        path = tmp_path / "state.db"
        Database(path).migrate()
        version = Database(path).connect().execute("PRAGMA user_version").fetchone()[0]
        assert version == SCHEMA_VERSION

    def test_creates_even_if_parent_directory_absent(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "없는디렉터리" / "state.db")
        db.migrate()
        assert db.path.exists()


class TestConnection:
    def test_opens_in_wal_mode(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        mode = db.connect().execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"

    def test_each_thread_has_its_own_connection(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        seen: list[int] = []

        def record() -> None:
            seen.append(id(db.connect()))

        worker = threading.Thread(target=record)
        worker.start()
        worker.join()

        assert seen and seen[0] != id(db.connect())


class FakeConn:
    """Fake that mimics only journal_mode. A real lock conflict needs another process, so unit tests raise instead."""

    def __init__(self, mode: str, fail_times: int = 0) -> None:
        self.mode = mode
        self.fail_times = fail_times
        self.executed: list[str] = []

    def execute(self, sql: str):  # type: ignore[no-untyped-def]
        self.executed.append(sql)
        if sql == "PRAGMA journal_mode":
            return FakeCursor((self.mode,))
        if sql == "PRAGMA journal_mode=WAL":
            if self.fail_times > 0:
                self.fail_times -= 1
                raise sqlite3.OperationalError("database is locked")
            self.mode = "wal"
            return FakeCursor(("wal",))
        return FakeCursor(None)


class FakeCursor:
    def __init__(self, row) -> None:  # type: ignore[no-untyped-def]
        self._row = row

    def fetchone(self):  # type: ignore[no-untyped-def]
        return self._row


class TestWalSwitch:
    """Two processes opening the same new DB must not die on the journal_mode=WAL lock."""

    def test_does_not_set_again_if_already_wal(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        conn = FakeConn(mode="wal")
        db._enable_wal(conn)  # type: ignore[arg-type]
        assert "PRAGMA journal_mode=WAL" not in conn.executed

    def test_retries_when_locked(self, tmp_path: Path) -> None:
        remainder_time: list[float] = []
        db = Database(tmp_path / "state.db", sleep=remainder_time.append)
        conn = FakeConn(mode="delete", fail_times=2)
        db._enable_wal(conn)  # type: ignore[arg-type]
        assert conn.mode == "wal"
        assert len(remainder_time) == 2

    def test_raises_an_exception_if_locked_to_the_end(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db", sleep=lambda _: None)
        conn = FakeConn(mode="delete", fail_times=99)
        with pytest.raises(sqlite3.OperationalError):
            db._enable_wal(conn)  # type: ignore[arg-type]


class TestTransaction:
    def test_rolls_back_on_exception(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()

        with pytest.raises(RuntimeError), db.transaction() as conn:
            conn.execute(
                "INSERT INTO audit (at, kind, payload) VALUES (1, 'k', '{}')"
            )
            raise RuntimeError("중단")

        assert db.connect().execute("SELECT COUNT(*) FROM audit").fetchone()[0] == 0

    def test_a_normal_exit_leaves_it(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()

        with db.transaction() as conn:
            conn.execute("INSERT INTO audit (at, kind, payload) VALUES (1, 'k', '{}')")

        assert db.connect().execute("SELECT COUNT(*) FROM audit").fetchone()[0] == 1


class TestSqliteRepository:
    def test_provides_row_lookup_in_common(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()

        class AuditRepo(SqliteRepository):
            def add(self, kind: str) -> None:
                self._execute(
                    "INSERT INTO audit (at, kind, payload) VALUES (?, ?, '{}')",
                    (1.0, kind),
                )

            def kinds(self) -> list[str]:
                return [r["kind"] for r in self._fetch_all("SELECT kind FROM audit")]

        repo = AuditRepo(db)
        repo.add("배포")
        assert repo.kinds() == ["배포"]

    def test_repository_inheriting_transaction_can_use_it(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()

        class Repo(SqliteRepository):
            def insert_twice_and_fail(self) -> None:
                with self._transaction() as conn:
                    conn.execute(
                        "INSERT INTO audit (at, kind, payload) VALUES (1, 'a', '{}')"
                    )
                    raise RuntimeError("중단")

        with pytest.raises(RuntimeError):
            Repo(db).insert_twice_and_fail()
        assert db.connect().execute("SELECT COUNT(*) FROM audit").fetchone()[0] == 0


def busy_timeout(db: Database) -> int:
    return int(db.connect().execute("PRAGMA busy_timeout").fetchone()[0])


class TestLockWaitBudget:

    def test_default_is_30_seconds(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        assert busy_timeout(db) == 30_000

    def test_standby_gets_shorter_within_budget(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        with db.latency_budget(0.25):
            assert busy_timeout(db) == 250

    def test_leaving_budget_returns_to_default(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        with db.latency_budget(0.25):
            pass
        assert busy_timeout(db) == 30_000

    def test_returns_to_default_even_on_exception(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        with pytest.raises(RuntimeError), db.latency_budget(0.25):
            raise RuntimeError("실패")
        assert busy_timeout(db) == 30_000

    def test_standby_is_short_even_on_first_connection_within_budget(self, tmp_path: Path) -> None:
        """Connection creation itself waits on locks; lowering the wait with PRAGMA after entering the context cannot
        bound the first connect.
        """
        db = Database(tmp_path / "state.db")
        db.migrate()
        measurement: list[int] = []

        def in_new_thread() -> None:
            with db.latency_budget(0.25):
                measurement.append(busy_timeout(db))

        worker = threading.Thread(target=in_new_thread)
        worker.start()
        worker.join()
        assert measurement == [250]

    def test_connection_made_within_budget_also_becomes_default_after_leaving(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        measurement: list[int] = []

        def in_new_thread() -> None:
            with db.latency_budget(0.25):
                db.connect()
            measurement.append(busy_timeout(db))

        worker = threading.Thread(target=in_new_thread)
        worker.start()
        worker.join()
        assert measurement == [30_000]

    def test_budget_is_separate_per_thread(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        measurement: list[int] = []

        def budgetless_thread() -> None:
            measurement.append(busy_timeout(db))

        with db.latency_budget(0.25):
            worker = threading.Thread(target=budgetless_thread)
            worker.start()
            worker.join()
        assert measurement == [30_000]


class TestBudgetReducesActualLockWait:
    """A PRAGMA-value check would also pass an implementation that lowers the budget after connecting; writing to a
    really locked DB tells them apart.
    """

    def test_gives_up_quickly_within_budget_when_writing_to_locked_db(self, tmp_path: Path) -> None:
        path = tmp_path / "state.db"
        db = Database(path)
        db.migrate()
        db.connect().execute("CREATE TABLE t (v INTEGER)")

        locking_side = sqlite3.connect(path, isolation_level=None)
        locking_side.execute("PRAGMA busy_timeout=0")
        locking_side.execute("BEGIN EXCLUSIVE")
        elapsed_time: list[float] = []
        error: list[str] = []

        def in_new_thread() -> None:
            start = time.monotonic()
            try:
                with db.latency_budget(0.05):
                    db.connect().execute("INSERT INTO t VALUES (1)")
            except sqlite3.OperationalError as exc:
                error.append(str(exc))
            elapsed_time.append(time.monotonic() - start)

        worker = threading.Thread(target=in_new_thread)
        worker.start()
        worker.join(timeout=10)
        locking_side.execute("ROLLBACK")
        locking_side.close()

        assert error, "잠긴 DB 에 썼는데 오류가 안 났다"
        assert elapsed_time[0] < 2.0, f"예산을 안 쓰고 기본 대기를 썼다 : {elapsed_time[0]:.1f}초"


class TestWalSwitchDoesNotRetryWithinBudget:
    """WAL switch retries sleep, which would defeat the budget on the intake thread."""

    @staticmethod
    def switch_blocked_db(tmp_path: Path, idle_time: list[float]) -> tuple[Database, sqlite3.Connection]:
        """In DELETE mode, when another connection holds the write lock, reading journal_mode works and only the WAL
        switch is blocked.
        """
        path = tmp_path / "state.db"
        preparation = sqlite3.connect(path, isolation_level=None)
        preparation.execute("PRAGMA journal_mode=DELETE")
        preparation.execute("CREATE TABLE t (v INTEGER)")
        preparation.close()

        locking_side = sqlite3.connect(path, isolation_level=None)
        locking_side.execute("PRAGMA busy_timeout=0")
        locking_side.execute("BEGIN IMMEDIATE")
        locking_side.execute("INSERT INTO t VALUES (1)")
        return Database(path, sleep=idle_time.append), locking_side

    def test_attempts_only_once_within_budget(self, tmp_path: Path) -> None:
        idle_time: list[float] = []
        db, locking_side = self.switch_blocked_db(tmp_path, idle_time)
        test_connection = sqlite3.connect(db.path, isolation_level=None, timeout=0)
        test_connection.execute("PRAGMA busy_timeout=0")
        try:
            with db.latency_budget(0.2), pytest.raises(sqlite3.OperationalError):
                db._enable_wal(test_connection)
        finally:
            locking_side.execute("ROLLBACK")
            locking_side.close()
            test_connection.close()
        assert idle_time == [], f"예산 안에서 재시도를 쉬었다 : {idle_time}"

    def test_outside_budget_retries(self, tmp_path: Path) -> None:
        idle_time: list[float] = []
        db, locking_side = self.switch_blocked_db(tmp_path, idle_time)
        test_connection = sqlite3.connect(db.path, isolation_level=None, timeout=0)
        test_connection.execute("PRAGMA busy_timeout=0")
        try:
            with pytest.raises(sqlite3.OperationalError):
                db._enable_wal(test_connection)
        finally:
            locking_side.execute("ROLLBACK")
            locking_side.close()
            test_connection.close()
        assert len(idle_time) == Database.WAL_ATTEMPTS - 1


class TestConcurrentMigration:
    """A late migrator must not re-run an ALTER already applied (duplicate column); each version is re-read under the
    lock.
    """

    class _StaleFirstRead:
        """Only the first user_version read returns 0, as if another process finished the migration in between."""

        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn
            self._stale = True

        def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
            if self._stale and sql.strip() == "PRAGMA user_version":
                self._stale = False
                return self._conn.execute("SELECT 0")
            return self._conn.execute(sql, *args)

        def __getattr__(self, name: str) -> object:
            return getattr(self._conn, name)

    def test_a_step_already_applied_is_skipped_even_if_the_version_read_first_is_stale(self, tmp_path: Path) -> None:
        path = tmp_path / "bot.db"
        Database(path).migrate()
        late = Database(path)
        proxy = self._StaleFirstRead(late.connect())
        late.connect = lambda: proxy  # type: ignore[method-assign,assignment,return-value]
        assert late.migrate() == SCHEMA_VERSION
        assert int(Database(path).connect().execute("PRAGMA user_version").fetchone()[0]) == SCHEMA_VERSION

    def test_does_not_fail_even_if_two_processes_migrate_concurrently(self, tmp_path: Path) -> None:
        path = tmp_path / "bot.db"
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def run() -> None:
            db = Database(path)
            db.connect()
            barrier.wait()
            try:
                db.migrate()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        assert int(Database(path).connect().execute("PRAGMA user_version").fetchone()[0]) == SCHEMA_VERSION
