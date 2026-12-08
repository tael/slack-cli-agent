from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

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
    def test_코드보다_새_스키마면_경고를_남긴다(self, tmp_path: Path, caplog) -> None:
        """Old code can run on a newer schema; do not block it, but log it."""
        path = tmp_path / "state.db"
        db = Database(path)
        db.migrate()
        db.connect().execute(f"PRAGMA user_version={SCHEMA_VERSION + 3}")
        with caplog.at_level("WARNING"):
            assert Database(path).migrate() == SCHEMA_VERSION + 3
        assert [r for r in caplog.records if str(SCHEMA_VERSION + 3) in r.getMessage()]

    def test_같은_판이면_경고하지_않는다(self, tmp_path: Path, caplog) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        with caplog.at_level("WARNING"):
            db.migrate()
        assert not caplog.records

    def test_새_DB_는_최신_버전으로_생성된다(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        assert db.migrate() == SCHEMA_VERSION
        assert {"jobs", "sessions", "audit", "reviews", "watch_jobs"} <= table_names(db)

    def test_두_번_적용해도_실패하지_않는다(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        assert db.migrate() == SCHEMA_VERSION

    def test_적용된_버전이_파일에_남는다(self, tmp_path: Path) -> None:
        path = tmp_path / "state.db"
        Database(path).migrate()
        version = Database(path).connect().execute("PRAGMA user_version").fetchone()[0]
        assert version == SCHEMA_VERSION

    def test_상위_디렉터리가_없어도_생성한다(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "없는디렉터리" / "state.db")
        db.migrate()
        assert db.path.exists()


class TestConnection:
    def test_WAL_모드로_연다(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        mode = db.connect().execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"

    def test_스레드마다_커넥션이_다르다(self, tmp_path: Path) -> None:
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


class TestWAL전환:
    """Two processes opening the same new DB must not die on the journal_mode=WAL lock."""

    def test_이미_WAL_이면_다시_설정하지_않는다(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        conn = FakeConn(mode="wal")
        db._enable_wal(conn)  # type: ignore[arg-type]
        assert "PRAGMA journal_mode=WAL" not in conn.executed

    def test_잠금이면_다시_시도한다(self, tmp_path: Path) -> None:
        잔_시간: list[float] = []
        db = Database(tmp_path / "state.db", sleep=잔_시간.append)
        conn = FakeConn(mode="delete", fail_times=2)
        db._enable_wal(conn)  # type: ignore[arg-type]
        assert conn.mode == "wal"
        assert len(잔_시간) == 2

    def test_끝까지_잠겨_있으면_예외를_낸다(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db", sleep=lambda _: None)
        conn = FakeConn(mode="delete", fail_times=99)
        with pytest.raises(sqlite3.OperationalError):
            db._enable_wal(conn)  # type: ignore[arg-type]


class TestTransaction:
    def test_예외가_나면_되돌린다(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()

        with pytest.raises(RuntimeError), db.transaction() as conn:
            conn.execute(
                "INSERT INTO audit (at, kind, payload) VALUES (1, 'k', '{}')"
            )
            raise RuntimeError("중단")

        assert db.connect().execute("SELECT COUNT(*) FROM audit").fetchone()[0] == 0

    def test_정상_종료하면_남는다(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()

        with db.transaction() as conn:
            conn.execute("INSERT INTO audit (at, kind, payload) VALUES (1, 'k', '{}')")

        assert db.connect().execute("SELECT COUNT(*) FROM audit").fetchone()[0] == 1


class TestSqliteRepository:
    def test_행_조회를_공통으로_제공한다(self, tmp_path: Path) -> None:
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

    def test_트랜잭션을_상속받은_저장소가_쓸_수_있다(self, tmp_path: Path) -> None:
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


class Test잠금대기예산:

    def test_기본은_30초다(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        assert busy_timeout(db) == 30_000

    def test_예산_안에서는_대기가_짧아진다(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        with db.latency_budget(0.25):
            assert busy_timeout(db) == 250

    def test_예산을_나가면_기본값으로_돌아온다(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        with db.latency_budget(0.25):
            pass
        assert busy_timeout(db) == 30_000

    def test_예외가_나도_기본값으로_돌아온다(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        with pytest.raises(RuntimeError), db.latency_budget(0.25):
            raise RuntimeError("실패")
        assert busy_timeout(db) == 30_000

    def test_예산_안에서_처음_연결해도_대기가_짧다(self, tmp_path: Path) -> None:
        """Connection creation itself waits on locks; lowering the wait with PRAGMA after entering the context cannot
        bound the first connect.
        """
        db = Database(tmp_path / "state.db")
        db.migrate()
        측정: list[int] = []

        def 새_스레드에서() -> None:
            with db.latency_budget(0.25):
                측정.append(busy_timeout(db))

        worker = threading.Thread(target=새_스레드에서)
        worker.start()
        worker.join()
        assert 측정 == [250]

    def test_예산_안에서_만든_연결도_나가면_기본값이_된다(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        측정: list[int] = []

        def 새_스레드에서() -> None:
            with db.latency_budget(0.25):
                db.connect()
            측정.append(busy_timeout(db))

        worker = threading.Thread(target=새_스레드에서)
        worker.start()
        worker.join()
        assert 측정 == [30_000]

    def test_예산은_스레드마다_따로다(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "state.db")
        db.migrate()
        측정: list[int] = []

        def 예산_없는_스레드() -> None:
            측정.append(busy_timeout(db))

        with db.latency_budget(0.25):
            worker = threading.Thread(target=예산_없는_스레드)
            worker.start()
            worker.join()
        assert 측정 == [30_000]


class Test예산은_실제_잠금대기를_줄인다:
    """A PRAGMA-value check would also pass an implementation that lowers the budget after connecting; writing to a
    really locked DB tells them apart.
    """

    def test_잠긴_DB_에_쓸_때_예산_안에서_금방_포기한다(self, tmp_path: Path) -> None:
        path = tmp_path / "state.db"
        db = Database(path)
        db.migrate()
        db.connect().execute("CREATE TABLE t (v INTEGER)")

        잠근쪽 = sqlite3.connect(path, isolation_level=None)
        잠근쪽.execute("PRAGMA busy_timeout=0")
        잠근쪽.execute("BEGIN EXCLUSIVE")
        걸린시간: list[float] = []
        오류: list[str] = []

        def 새_스레드에서() -> None:
            시작 = time.monotonic()
            try:
                with db.latency_budget(0.2):
                    db.connect().execute("INSERT INTO t VALUES (1)")
            except sqlite3.OperationalError as exc:
                오류.append(str(exc))
            걸린시간.append(time.monotonic() - 시작)

        worker = threading.Thread(target=새_스레드에서)
        worker.start()
        worker.join(timeout=10)
        잠근쪽.execute("ROLLBACK")
        잠근쪽.close()

        assert 오류, "잠긴 DB 에 썼는데 오류가 안 났다"
        assert 걸린시간[0] < 2.0, f"예산을 안 쓰고 기본 대기를 썼다 : {걸린시간[0]:.1f}초"


class TestWAL전환은_예산_안에서_재시도를_안_한다:
    """WAL switch retries sleep, which would defeat the budget on the intake thread."""

    @staticmethod
    def 전환이_막힌_DB(tmp_path: Path, 쉰시간: list[float]) -> tuple[Database, sqlite3.Connection]:
        """In DELETE mode, when another connection holds the write lock, reading journal_mode works and only the WAL
        switch is blocked.
        """
        path = tmp_path / "state.db"
        준비 = sqlite3.connect(path, isolation_level=None)
        준비.execute("PRAGMA journal_mode=DELETE")
        준비.execute("CREATE TABLE t (v INTEGER)")
        준비.close()

        잠근쪽 = sqlite3.connect(path, isolation_level=None)
        잠근쪽.execute("PRAGMA busy_timeout=0")
        잠근쪽.execute("BEGIN IMMEDIATE")
        잠근쪽.execute("INSERT INTO t VALUES (1)")
        return Database(path, sleep=쉰시간.append), 잠근쪽

    def test_예산_안에서는_한_번만_시도한다(self, tmp_path: Path) -> None:
        쉰시간: list[float] = []
        db, 잠근쪽 = self.전환이_막힌_DB(tmp_path, 쉰시간)
        시험연결 = sqlite3.connect(db.path, isolation_level=None, timeout=0)
        시험연결.execute("PRAGMA busy_timeout=0")
        try:
            with db.latency_budget(0.2), pytest.raises(sqlite3.OperationalError):
                db._enable_wal(시험연결)
        finally:
            잠근쪽.execute("ROLLBACK")
            잠근쪽.close()
            시험연결.close()
        assert 쉰시간 == [], f"예산 안에서 재시도를 쉬었다 : {쉰시간}"

    def test_예산_밖에서는_재시도한다(self, tmp_path: Path) -> None:
        쉰시간: list[float] = []
        db, 잠근쪽 = self.전환이_막힌_DB(tmp_path, 쉰시간)
        시험연결 = sqlite3.connect(db.path, isolation_level=None, timeout=0)
        시험연결.execute("PRAGMA busy_timeout=0")
        try:
            with pytest.raises(sqlite3.OperationalError):
                db._enable_wal(시험연결)
        finally:
            잠근쪽.execute("ROLLBACK")
            잠근쪽.close()
            시험연결.close()
        assert len(쉰시간) == Database.WAL_ATTEMPTS - 1


class Test동시_마이그레이션:
    """A late migrator must not re-run an ALTER already applied (duplicate column); each version is re-read under the
    lock.
    """

    class _StaleFirstRead:
        """Only the first user_version read returns 0, as if another process finished the migration in between."""

        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn
            self._stale = True

        def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
            if self._stale and sql.strip() == "PRAGMA user_version":
                self._stale = False
                return self._conn.execute("SELECT 0")
            return self._conn.execute(sql, *args)

        def __getattr__(self, name: str) -> object:
            return getattr(self._conn, name)

    def test_먼저_읽은_버전이_낡아도_적용된_단계를_건너뛴다(self, tmp_path: Path) -> None:
        path = tmp_path / "bot.db"
        Database(path).migrate()
        late = Database(path)
        proxy = self._StaleFirstRead(late.connect())
        late.connect = lambda: proxy  # type: ignore[method-assign,assignment,return-value]
        assert late.migrate() == SCHEMA_VERSION
        assert int(Database(path).connect().execute("PRAGMA user_version").fetchone()[0]) == SCHEMA_VERSION

    def test_두_프로세스가_동시에_마이그레이션해도_실패하지_않는다(self, tmp_path: Path) -> None:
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
