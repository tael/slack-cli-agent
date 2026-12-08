"""Pins that the watch job schema holds every value the original behavior needs.

Without a column for the ts of the message carrying the watch mark reaction,
removing it and adding the done mark on completion could not be implemented.
"""

from __future__ import annotations

import sqlite3

from slack_cli_agent.storage.schema import MIGRATIONS, SCHEMA_VERSION


def column_list(db) -> set[str]:
    return {row[1] for row in db.execute("PRAGMA table_info(watch_jobs)")}


class TestWatchJobSchema:
    def test_schema_version_goes_up(self) -> None:
        """Pins that the watch job columns arrived at step v3. Checks the step number, not
        the total version count, so later steps do not break this test.
        """
        assert 3 in [step[0] for step in MIGRATIONS]
        assert [step[0] for step in MIGRATIONS] == list(range(1, SCHEMA_VERSION + 1))

    def test_it_stores_the_reaction_target_message(self, database) -> None:
        assert "msg_ts" in column_list(database.connect())

    def test_stores_the_confirmation_count(self, database) -> None:
        """Without the number of checks done, no cap can be set."""
        assert "checks" in column_list(database.connect())

    def test_stores_execute_permission(self, database) -> None:
        assert "trust_level" in column_list(database.connect())

    def test_there_is_a_slot_for_the_plugin_to_use(self, database) -> None:
        assert "extra" in column_list(database.connect())

    def test_db_built_with_v2_also_upgrades_to_latest(self, tmp_path) -> None:
        path = tmp_path / "v2.db"
        connection = sqlite3.connect(path)
        for step in MIGRATIONS[:2]:
            for sentence in step[2]:
                connection.execute(sentence)
        connection.execute("PRAGMA user_version = 2")
        connection.commit()
        connection.close()

        from slack_cli_agent.storage.database import Database

        db = Database(path)
        db.migrate()
        assert {"msg_ts", "checks", "trust_level", "extra"} <= column_list(db.connect())
        assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION

    def test_existing_row_remains_at_default_value(self, tmp_path) -> None:
        path = tmp_path / "v2rows.db"
        connection = sqlite3.connect(path)
        for step in MIGRATIONS[:2]:
            for sentence in step[2]:
                connection.execute(sentence)
        connection.execute(
            "INSERT INTO watch_jobs (channel, thread_ts, condition, created_at)"
            " VALUES ('C1', '111.1', '배포 확인', 100.0)"
        )
        connection.execute("PRAGMA user_version = 2")
        connection.commit()
        connection.close()

        from slack_cli_agent.storage.database import Database

        db = Database(path)
        db.migrate()
        row = db.connect().execute(
            "SELECT msg_ts, checks, trust_level, extra FROM watch_jobs"
        ).fetchone()
        assert tuple(row) == ("", 0, 0, "")


class TestRunnerSlotColumn:
    """Existing rows upgraded to v5 stay empty, and lookups must not break on them.

    Looking only at the ALTER TABLE default does not show what actually went into real rows.
    """

    def _insert_watch_row_into_v4(self, tmp_path):
        path = tmp_path / "v4rows.db"
        connection = sqlite3.connect(path)
        for step in MIGRATIONS[:4]:
            for sentence in step[2]:
                connection.execute(sentence)
        connection.execute(
            "INSERT INTO watch_jobs (channel, thread_ts, condition, created_at)"
            " VALUES ('C1', '111.1', '배포 확인', 100.0)"
        )
        connection.execute("PRAGMA user_version = 4")
        connection.commit()
        connection.close()
        return path

    def test_existing_row_has_two_columns_as_empty_strings(self, tmp_path) -> None:
        from slack_cli_agent.storage.database import Database

        db = Database(self._insert_watch_row_into_v4(tmp_path))
        db.migrate()

        row = db.connect().execute("SELECT workdir, run_id FROM watch_jobs").fetchone()
        assert tuple(row) == ("", "")

    def test_existing_row_is_also_read_back_by_queue_lookup(self, tmp_path) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue
        from slack_cli_agent.storage.database import Database

        db = Database(self._insert_watch_row_into_v4(tmp_path))
        db.migrate()

        job = WatchJobQueue(db).due(now=200.0, min_gap=0.0)
        assert [(item.workdir, item.run_id) for item in job] == [("", "")]


class TestActiveWatchIdempotency:
    """If the worker dies after the pipeline created a watch row, reclaim requeues the job and the rerun would add a
    second watch.
    """

    def test_same_message_never_gets_two_active_watches(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        first_one = q.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        second = q.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")

        assert second == first_one
        assert len(q.due(2000.0, 0.0)) == 1

    def test_registered_again_after_done(self, database) -> None:
        """Attaching a new watch to the same message is not blocked per se; once the
        earlier one is done, no duplicate report results.
        """
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        first_one = q.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        q.mark_done(first_one)
        second = q.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")

        assert second != first_one
        assert len(q.due(2000.0, 0.0)) == 1

    def test_no_restriction_is_applied_when_there_is_no_marker_target(self, database) -> None:
        """A row with an empty msg_ts points at no message, so rows cannot be treated as the same."""
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        # Use two watches with clearly different targets. Plain-text watches with no
        # target mark merge into the thread's condition watch, which is not under test here.
        first_check = "dag_id=ingest_orders_daily 확인"
        second_check = "dag_id=billing_export_weekly 확인"
        assert q.enqueue("C1", "111.1", first_check) != q.enqueue("C1", "111.1", second_check)
        assert len(q.due(2000.0, 0.0)) == 2

    def test_other_channels_are_counted_separately(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "가", msg_ts="222.2")
        q.enqueue("C2", "111.1", "나", msg_ts="222.2")
        assert len(q.due(2000.0, 0.0)) == 2

    def test_existing_duplicates_db_also_comes_up(self, tmp_path) -> None:
        """A production DB that already has duplicate rows cannot take the constraint as
        is; if the upgrade fails the bot cannot start.
        """
        path = tmp_path / "v5.db"
        connection = sqlite3.connect(path)
        for step in MIGRATIONS[:5]:
            for sentence in step[2]:
                connection.execute(sentence)
        connection.execute("PRAGMA user_version = 5")
        for _ in range(2):
            connection.execute(
                "INSERT INTO watch_jobs (channel, thread_ts, condition, created_at, "
                "last_run, done, msg_ts) VALUES ('C1', '111.1', '배포', 1000.0, NULL, 0, '222.2')"
            )
        connection.commit()
        connection.close()

        from slack_cli_agent.storage.database import Database

        db = Database(path)
        db.migrate()
        remaining_number = db.connect().execute(
            "SELECT COUNT(*) FROM watch_jobs WHERE done = 0"
        ).fetchone()[0]
        assert remaining_number == 1
        assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION

    def test_asks_whether_there_is_an_active_watch(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        job_id = q.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        assert q.active_watch("C1", "222.2") is True
        assert q.active_watch("C1", "333.3") is False
        assert q.active_watch("C2", "222.2") is False

        q.mark_done(job_id)
        assert q.active_watch("C1", "222.2") is False


class TestWatchDeadlineColumn:
    def test_due_at_column_exists(self, database) -> None:
        assert "due_at" in column_list(database.connect())

    def test_existing_row_has_empty_due_at(self, tmp_path) -> None:
        path = tmp_path / "v9.db"
        connection = sqlite3.connect(path)
        for step in MIGRATIONS[:9]:
            for sentence in step[2]:
                connection.execute(sentence)
        connection.execute(
            "INSERT INTO watch_jobs (channel, thread_ts, condition, created_at)"
            " VALUES ('C1', '111.1', '배포 확인', 100.0)"
        )
        connection.execute("PRAGMA user_version = 9")
        connection.commit()
        connection.close()

        from slack_cli_agent.storage.database import Database

        db = Database(path)
        db.migrate()
        row = db.connect().execute("SELECT due_at FROM watch_jobs").fetchone()
        assert tuple(row) == (None,)

    def test_a_deadline_gets_registered(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        job_id = q.enqueue("C1", "111.1", "배포 확인", due_at=5000.0)
        job = q.due(now=5000.0, min_gap=0.0)
        assert [j.id for j in job] == [job_id]
        assert job[0].due_at == 5000.0

    def test_before_the_deadline_it_is_excluded_from_check_targets(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "배포 확인", due_at=5000.0)
        assert q.due(now=4999.0, min_gap=0.0) == []

    def test_it_is_a_check_target_once_the_deadline_passes(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "배포 확인", due_at=5000.0)
        assert len(q.due(now=5000.0, min_gap=0.0)) == 1

    def test_without_a_deadline_it_is_a_check_target_as_usual(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "배포 확인")
        assert len(q.due(now=1000.0, min_gap=0.0)) == 1

    def test_giving_up_age_counts_from_the_deadline(self, database) -> None:
        """A job with a due time ages from that deadline, not from creation."""
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "배포 확인", due_at=5000.0)
        # Registered, then 4000 seconds pass, but only 100 seconds since the due time
        # (5000.0), so it is not given up even with max_age=500.
        assert q.expired(now=5100.0, max_age=500.0) == []
        assert len(q.expired(now=5600.0, max_age=500.0)) == 1

    def test_item_without_deadline_counts_age_from_creation_time(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "배포 확인")
        assert q.expired(now=1499.0, max_age=500.0) == []
        assert len(q.expired(now=1500.0, max_age=500.0)) == 1


class TestSameTargetWatchReplacement:
    def test_same_thread_same_target_closes_existing_item_and_replaces_with_new(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        first_one = q.enqueue(
            "C1", "111.1", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26",
        )
        second = q.enqueue(
            "C1", "111.1",
            "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26 재시도 확인",
        )

        assert second != first_one
        job = q.due(now=2000.0, min_gap=0.0)
        assert [j.id for j in job] == [second]

    def test_if_targets_differ_both_remain(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26")
        q.enqueue("C1", "111.1", "dag_id=billing_export_weekly run_id=scheduled__2026-10-01")

        assert len(q.due(now=2000.0, min_gap=0.0)) == 2

    def test_another_thread_is_not_replaced(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue("C1", "111.1", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26")
        q.enqueue("C1", "222.2", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26")

        assert len(q.due(now=2000.0, min_gap=0.0)) == 2

    def test_items_with_and_without_a_deadline_do_not_replace_each_other(self, database) -> None:
        """A promise with a due time is separate; a plain watch must not delete a timed watch."""
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        q.enqueue(
            "C1", "111.1", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26",
            due_at=5000.0,
        )
        q.enqueue("C1", "111.1", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26")

        assert len(q.due(now=5000.0, min_gap=0.0)) == 2

    def test_already_done_item_is_not_replacement_target(self, database) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        q = WatchJobQueue(database, now=lambda: 1000.0)
        first_one = q.enqueue("C1", "111.1", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26")
        q.mark_done(first_one)
        second = q.enqueue("C1", "111.1", "dag_id=ingest_orders_daily run_id=scheduled__2026-09-26")

        job = q.due(now=2000.0, min_gap=0.0)
        assert [j.id for j in job] == [second]
