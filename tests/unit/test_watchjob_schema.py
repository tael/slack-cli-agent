"""Pins that the watch job schema holds every value the original behavior needs.

Without a column for the ts of the message carrying the watch mark reaction,
removing it and adding the done mark on completion could not be implemented.
"""

from __future__ import annotations

import sqlite3

from slack_cli_agent.storage.schema import MIGRATIONS, SCHEMA_VERSION


def 컬럼목록(db) -> set[str]:
    return {행[1] for 행 in db.execute("PRAGMA table_info(watch_jobs)")}


class Test감시작업스키마:
    def test_스키마버전이올라간다(self) -> None:
        """Pins that the watch job columns arrived at step v3. Checks the step number, not
        the total version count, so later steps do not break this test.
        """
        assert 3 in [단계[0] for 단계 in MIGRATIONS]
        assert [단계[0] for 단계 in MIGRATIONS] == list(range(1, SCHEMA_VERSION + 1))

    def test_리액션대상메시지를저장한다(self, database) -> None:
        assert "msg_ts" in 컬럼목록(database.connect())

    def test_확인횟수를저장한다(self, database) -> None:
        """Without the number of checks done, no cap can be set."""
        assert "checks" in 컬럼목록(database.connect())

    def test_실행권한을저장한다(self, database) -> None:
        assert "trust_level" in 컬럼목록(database.connect())

    def test_플러그인이쓸자리가있다(self, database) -> None:
        assert "extra" in 컬럼목록(database.connect())

    def test_v2로만든DB도최신으로올라간다(self, tmp_path) -> None:
        경로 = tmp_path / "v2.db"
        연결 = sqlite3.connect(경로)
        for 단계 in MIGRATIONS[:2]:
            for 문장 in 단계[2]:
                연결.execute(문장)
        연결.execute("PRAGMA user_version = 2")
        연결.commit()
        연결.close()

        from slack_cli_agent.storage.database import Database

        db = Database(경로)
        db.migrate()
        assert {"msg_ts", "checks", "trust_level", "extra"} <= 컬럼목록(db.connect())
        assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION

    def test_기존행은기본값으로남는다(self, tmp_path) -> None:
        경로 = tmp_path / "v2rows.db"
        연결 = sqlite3.connect(경로)
        for 단계 in MIGRATIONS[:2]:
            for 문장 in 단계[2]:
                연결.execute(문장)
        연결.execute(
            "INSERT INTO watch_jobs (channel, thread_ts, condition, created_at)"
            " VALUES ('C1', '111.1', '배포 확인', 100.0)"
        )
        연결.execute("PRAGMA user_version = 2")
        연결.commit()
        연결.close()

        from slack_cli_agent.storage.database import Database

        db = Database(경로)
        db.migrate()
        행 = db.connect().execute(
            "SELECT msg_ts, checks, trust_level, extra FROM watch_jobs"
        ).fetchone()
        assert tuple(행) == ("", 0, 0, "")


class Test실행자리컬럼:
    """Existing rows upgraded to v5 stay empty, and lookups must not break on them.

    Looking only at the ALTER TABLE default does not show what actually went into real rows.
    """

    def _v4에_감시행을_넣는다(self, tmp_path):
        경로 = tmp_path / "v4rows.db"
        연결 = sqlite3.connect(경로)
        for 단계 in MIGRATIONS[:4]:
            for 문장 in 단계[2]:
                연결.execute(문장)
        연결.execute(
            "INSERT INTO watch_jobs (channel, thread_ts, condition, created_at)"
            " VALUES ('C1', '111.1', '배포 확인', 100.0)"
        )
        연결.execute("PRAGMA user_version = 4")
        연결.commit()
        연결.close()
        return 경로

    def test_기존행은_두_컬럼이_빈_문자열이다(self, tmp_path) -> None:
        from slack_cli_agent.storage.database import Database

        db = Database(self._v4에_감시행을_넣는다(tmp_path))
        db.migrate()

        행 = db.connect().execute("SELECT workdir, run_id FROM watch_jobs").fetchone()
        assert tuple(행) == ("", "")

    def test_기존행도_큐_조회로_되읽힌다(self, tmp_path) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue
        from slack_cli_agent.storage.database import Database

        db = Database(self._v4에_감시행을_넣는다(tmp_path))
        db.migrate()

        작업 = WatchJobQueue(db).due(now=200.0, min_gap=0.0)
        assert [(항목.workdir, 항목.run_id) for 항목 in 작업] == [("", "")]


class Test활성감시멱등:
    """If the worker dies after the pipeline created a watch row, reclaim requeues the job and the rerun would add a
    second watch.
    """

    def test_같은_메시지에_활성_감시가_둘_안_생긴다(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        첫번째 = q.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        두번째 = q.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")

        assert 두번째 == 첫번째
        assert len(q.due(2000.0, 0.0)) == 1

    def test_완료된_뒤에는_다시_등록된다(self, database) -> None:
        """Attaching a new watch to the same message is not blocked per se; once the
        earlier one is done, no duplicate report results.
        """
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        첫번째 = q.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        q.mark_done(첫번째)
        두번째 = q.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")

        assert 두번째 != 첫번째
        assert len(q.due(2000.0, 0.0)) == 1

    def test_표식_대상이_없으면_제약을_안_건다(self, database) -> None:
        """A row with an empty msg_ts points at no message, so rows cannot be treated as the same."""
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        # Use two watches with clearly different targets. Plain-text watches with no
        # target mark merge into the thread's condition watch, which is not under test here.
        가 = "dag_id=ingest_orders_daily 확인"
        나 = "dag_id=billing_export_weekly 확인"
        assert q.enqueue("C1", "111.1", 가) != q.enqueue("C1", "111.1", 나)
        assert len(q.due(2000.0, 0.0)) == 2

    def test_다른_채널은_따로_센다(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "가", msg_ts="222.2")
        q.enqueue("C2", "111.1", "나", msg_ts="222.2")
        assert len(q.due(2000.0, 0.0)) == 2

    def test_이미_중복이_있는_DB도_올라간다(self, tmp_path) -> None:
        """A production DB that already has duplicate rows cannot take the constraint as
        is; if the upgrade fails the bot cannot start.
        """
        경로 = tmp_path / "v5.db"
        연결 = sqlite3.connect(경로)
        for 단계 in MIGRATIONS[:5]:
            for 문장 in 단계[2]:
                연결.execute(문장)
        연결.execute("PRAGMA user_version = 5")
        for _ in range(2):
            연결.execute(
                "INSERT INTO watch_jobs (channel, thread_ts, condition, created_at, "
                "last_run, done, msg_ts) VALUES ('C1', '111.1', '배포', 1000.0, NULL, 0, '222.2')"
            )
        연결.commit()
        연결.close()

        from slack_cli_agent.storage.database import Database

        db = Database(경로)
        db.migrate()
        남은수 = db.connect().execute(
            "SELECT COUNT(*) FROM watch_jobs WHERE done = 0"
        ).fetchone()[0]
        assert 남은수 == 1
        assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION

    def test_활성_감시가_있는지_묻는다(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        job_id = q.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        assert q.active_watch("C1", "222.2") is True
        assert q.active_watch("C1", "333.3") is False
        assert q.active_watch("C2", "222.2") is False

        q.mark_done(job_id)
        assert q.active_watch("C1", "222.2") is False


class Test감시기한컬럼:
    def test_due_at컬럼이있다(self, database) -> None:
        assert "due_at" in 컬럼목록(database.connect())

    def test_기존행은due_at이_비어있다(self, tmp_path) -> None:
        경로 = tmp_path / "v9.db"
        연결 = sqlite3.connect(경로)
        for 단계 in MIGRATIONS[:9]:
            for 문장 in 단계[2]:
                연결.execute(문장)
        연결.execute(
            "INSERT INTO watch_jobs (channel, thread_ts, condition, created_at)"
            " VALUES ('C1', '111.1', '배포 확인', 100.0)"
        )
        연결.execute("PRAGMA user_version = 9")
        연결.commit()
        연결.close()

        from slack_cli_agent.storage.database import Database

        db = Database(경로)
        db.migrate()
        행 = db.connect().execute("SELECT due_at FROM watch_jobs").fetchone()
        assert tuple(행) == (None,)

    def test_기한이_등록된다(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        job_id = q.enqueue("C1", "111.1", "배포 확인", due_at=5000.0)
        작업 = q.due(now=5000.0, min_gap=0.0)
        assert [j.id for j in 작업] == [job_id]
        assert 작업[0].due_at == 5000.0

    def test_기한_전에는_확인_대상에서_빠진다(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "배포 확인", due_at=5000.0)
        assert q.due(now=4999.0, min_gap=0.0) == []

    def test_기한이_지나면_확인_대상이다(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "배포 확인", due_at=5000.0)
        assert len(q.due(now=5000.0, min_gap=0.0)) == 1

    def test_기한이_없으면_평소대로_확인_대상이다(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "배포 확인")
        assert len(q.due(now=1000.0, min_gap=0.0)) == 1

    def test_포기_나이는_기한부터_센다(self, database) -> None:
        """A job with a due time ages from that deadline, not from creation."""
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "배포 확인", due_at=5000.0)
        # Registered, then 4000 seconds pass, but only 100 seconds since the due time
        # (5000.0), so it is not given up even with max_age=500.
        assert q.expired(now=5100.0, max_age=500.0) == []
        assert len(q.expired(now=5600.0, max_age=500.0)) == 1

    def test_기한_없는_건은_생성시각부터_나이를_센다(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "배포 확인")
        assert q.expired(now=1499.0, max_age=500.0) == []
        assert len(q.expired(now=1500.0, max_age=500.0)) == 1


class Test같은대상_감시_교체:
    def test_같은_스레드_같은_대상이면_기존_건이_닫히고_새_건으로_바뀐다(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        첫번째 = q.enqueue(
            "C1", "111.1", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26",
        )
        두번째 = q.enqueue(
            "C1", "111.1",
            "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26 재시도 확인",
        )

        assert 두번째 != 첫번째
        작업 = q.due(now=2000.0, min_gap=0.0)
        assert [j.id for j in 작업] == [두번째]

    def test_대상이_다르면_둘_다_남는다(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26")
        q.enqueue("C1", "111.1", "dag_id=billing_export_weekly run_id=scheduled__2026-10-01")

        assert len(q.due(now=2000.0, min_gap=0.0)) == 2

    def test_다른_스레드는_교체하지_않는다(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26")
        q.enqueue("C1", "222.2", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26")

        assert len(q.due(now=2000.0, min_gap=0.0)) == 2

    def test_기한_있는_건과_없는_건은_서로_교체하지_않는다(self, database) -> None:
        """A promise with a due time is separate; a plain watch must not delete a timed watch."""
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue(
            "C1", "111.1", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26",
            due_at=5000.0,
        )
        q.enqueue("C1", "111.1", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26")

        assert len(q.due(now=5000.0, min_gap=0.0)) == 2

    def test_이미_완료된_건은_교체_대상이_아니다(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        첫번째 = q.enqueue("C1", "111.1", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26")
        q.mark_done(첫번째)
        두번째 = q.enqueue("C1", "111.1", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26")

        작업 = q.due(now=2000.0, min_gap=0.0)
        assert [j.id for j in 작업] == [두번째]
