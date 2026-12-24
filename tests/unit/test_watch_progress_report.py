"""A watch past its promised next-check time posts an interim note instead of staying silent."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any, cast

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.pipeline_watch import WatchFollowUp
from slack_cli_agent.engine.base import NO_DETAIL, EngineResponse
from slack_cli_agent.guard.watch import WATCH_STILL_TAG
from slack_cli_agent.reliability.watchjobs import WatchJobPort, WatchJobQueue
from slack_cli_agent.reliability.watchresult import WatchOutcome, WatchResultReader
from slack_cli_agent.reliability.watchrunner import WatchJobChecker
from slack_cli_agent.storage.database import Database
from slack_cli_agent.storage.schema import MIGRATIONS, SCHEMA_VERSION

T0 = 1_700_000_000.0


def _still(body: str = "") -> EngineResponse:
    return EngineResponse(
        ok=True, body=f"{body} {WATCH_STILL_TAG}".strip(), session_id=None, model_actual=None,
        elapsed=0.0, turns=None, usage=None, failure_reason=None, failure_detail=NO_DETAIL,
    )


@dataclass
class _Publisher:
    posts: list[tuple[str, str, str]] = field(default_factory=list)

    def post(self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False):
        self.posts.append((channel, thread_ts, text))
        return "9.9"


class _Channels:
    def get(self, channel_id: str) -> None:
        return None


class _Results:
    def __init__(self, outcome: WatchOutcome) -> None:
        self._outcome = outcome

    def read(self, run_id: str) -> WatchOutcome:
        return self._outcome


class _Clock:
    def __init__(self) -> None:
        self.now = T0


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def queue(database: Database, clock: _Clock) -> WatchJobQueue:
    return WatchJobQueue(database, now=lambda: clock.now)


def _checker(queue, clock, publisher, *, response=None, outcome=WatchOutcome.UNKNOWN):
    return WatchJobChecker(
        queue=queue,
        run_check=lambda job, oc: response or _still(),
        results=cast(WatchResultReader, _Results(outcome)),
        publisher=publisher,
        channels=_Channels(),
        settings=RuntimeSettings().override({}),
        now=lambda: clock.now,
    )


def _job(queue: WatchJobQueue):
    return queue._fetch_one("SELECT * FROM watch_jobs ORDER BY id DESC")


class TestInterimReport:
    def test_still_past_its_deadline_posts_once_and_pushes_the_deadline(self, queue, clock) -> None:
        queue.enqueue("C1", "1.1", "배포 확인\n둘째 줄", report_due_at=T0 + 600)
        pub = _Publisher()
        c = _checker(queue, clock, pub, response=_still("- 미충족 : 프로세스 B 가 아직 안 뜸"))
        clock.now = T0 + 700
        c.check_once()

        assert len(pub.posts) == 1
        text = pub.posts[0][2]
        assert text.startswith("진행 중입니다.\n남은 일 : 프로세스 B 가 아직 안 뜸\n")
        assert "배포 확인" not in text
        assert "다음 확인은 " in text and text.endswith(" 입니다.")
        assert WATCH_STILL_TAG not in text
        row = _job(queue)
        assert row["report_due_at"] == T0 + 700 + 1800
        assert row["reports_sent"] == 1
        assert row["done"] == 0
        assert row["due_at"] is None

    def test_omits_that_line_if_no_extraction_condition(self, queue, clock) -> None:
        queue.enqueue("C1", "1.1", "배포 확인", report_due_at=T0)
        pub = _Publisher()
        _checker(queue, clock, pub).check_once()
        clock.now = T0 + 400
        _checker(queue, clock, pub).check_once()

        assert len(pub.posts) == 1
        text = pub.posts[0][2]
        assert text.startswith("진행 중입니다. 지켜보던 작업이 약속한 확인 시각까지 끝나지 않았습니다.")
        assert "남은 일" not in text and "배포 확인" not in text

    def test_does_not_post_before_the_deadline(self, queue, clock) -> None:
        queue.enqueue("C1", "1.1", "배포 확인", report_due_at=T0 + 5000)
        pub = _Publisher()
        clock.now = T0 + 400
        _checker(queue, clock, pub).check_once()

        assert pub.posts == []
        assert _job(queue)["reports_sent"] == 0

    def test_old_rows_without_a_deadline_are_not_posted(self, queue, clock) -> None:
        queue.enqueue("C1", "1.1", "배포 확인")
        pub = _Publisher()
        clock.now = T0 + 400
        _checker(queue, clock, pub).check_once()

        assert pub.posts == []

    def test_posts_at_most_three_times(self, queue, clock) -> None:
        queue.enqueue("C1", "1.1", "배포 확인", report_due_at=T0)
        pub = _Publisher()
        c = _checker(queue, clock, pub)
        for i in range(1, 8):
            clock.now = T0 + i * 2000
            c.check_once()

        assert len(pub.posts) == 3
        assert _job(queue)["reports_sent"] == 3
        assert all("다음 확인은 " in p[2] for p in pub.posts[:2])
        assert "마지막" in pub.posts[2][2] and "다음 확인은 " not in pub.posts[2][2]
        assert _job(queue)["done"] == 0

    def test_running_past_its_deadline_posts_without_calling_the_engine(self, queue, clock) -> None:
        queue.enqueue("C1", "1.1", "배포 확인", report_due_at=T0 + 100, run_id="r1")
        pub = _Publisher()
        calls: list[Any] = []

        def run_check(job, outcome):
            calls.append(job)
            return _still()

        c = WatchJobChecker(
            queue=queue, run_check=run_check, results=cast(WatchResultReader, _Results(WatchOutcome.RUNNING)),
            publisher=pub, channels=_Channels(), settings=RuntimeSettings().override({}),
            now=lambda: clock.now,
        )
        clock.now = T0 + 400
        c.check_once()

        assert calls == []
        assert len(pub.posts) == 1
        assert _job(queue)["checks"] == 0


def _late_post(queue, clock, condition, response=None, outcome=WatchOutcome.UNKNOWN) -> str:
    queue.enqueue("C1", "1.1", condition, report_due_at=T0, run_id="r1")
    pub = _Publisher()
    clock.now = T0 + 400
    _checker(queue, clock, pub, response=response, outcome=outcome).check_once()
    assert len(pub.posts) == 1
    return pub.posts[0][2]


class TestProgressDetail:
    def test_two_lines_of_the_still_reply_are_posted(self, queue, clock) -> None:
        reply = "작업 : sca PR 2건 머지와 운영 반영\n남은 일 : #857 필수 체크 대기\n"
        text = _late_post(queue, clock, "PR 857 확인", _still(reply))

        assert text.startswith(
            "진행 중입니다. 작업 : sca PR 2건 머지와 운영 반영\n남은 일 : #857 필수 체크 대기\n다음 확인은 "
        )
        assert "[[" not in text

    def test_each_line_is_capped(self, queue, clock) -> None:
        text = _late_post(queue, clock, "x", _still("작업 : " + "가" * 500 + "\n남은 일 : " + "나" * 500))

        assert max(len(line) for line in text.splitlines()) < 230

    def test_tag_only_reply_shows_the_title_not_the_condition(self, queue, clock) -> None:
        text = _late_post(queue, clock, "운영 반영 | /secret/path 의 boot.json 확인")

        assert text.startswith("진행 중입니다. 작업 : 운영 반영\n")
        assert "secret" not in text

    @pytest.mark.parametrize("condition", ["/secret/path 확인", "가" * 41 + " | 확인", "a\nb | 확인"])
    def test_without_a_title_the_condition_stays_private(self, queue, clock, condition) -> None:
        text = _late_post(queue, clock, condition)

        assert "작업 :" not in text and condition.split(" | ")[0] not in text

    def test_running_shows_the_title_without_calling_the_engine(self, queue, clock) -> None:
        text = _late_post(queue, clock, "전체 시험 실행 | /tmp/x.log 확인", outcome=WatchOutcome.RUNNING)

        assert text.startswith("진행 중입니다. 작업 : 전체 시험 실행\n남은 일 : 백그라운드 작업 종료 대기\n")
        assert _job(queue)["checks"] == 0

    def test_empty_done_report_carries_the_title(self, queue, clock) -> None:
        queue.enqueue("C1", "1.1", "운영 반영 | /secret/path 확인", run_id="r1")
        pub = _Publisher()
        clock.now = T0 + 400
        done = EngineResponse(
            ok=True, body="", session_id=None, model_actual=None, elapsed=0.0, turns=None,
            usage=None, failure_reason=None, failure_detail=NO_DETAIL,
        )
        _checker(queue, clock, pub, response=done, outcome=WatchOutcome.FAILED).check_once()

        assert "실패" in pub.posts[0][2] and "작업 : 운영 반영" in pub.posts[0][2]
        assert "secret" not in pub.posts[0][2]


class TestRegisteredValue:
    def test_enqueue_stores_report_due_at(self, queue) -> None:
        queue.enqueue("C1", "1.1", "배포 확인", due_at=None, report_due_at=T0 + 600)
        row = _job(queue)
        assert row["report_due_at"] == T0 + 600
        assert row["due_at"] is None

    def test_guidance_clock_time_equals_stored_clock_time(self) -> None:
        saved: dict[str, Any] = {}

        class _Queue:
            def enqueue(self, *args, **kwargs):
                saved.update(kwargs)
                return 1

        p = WatchFollowUp.__new__(WatchFollowUp)
        p._watch_eta_sec = 600
        p._watch_queue = cast(WatchJobPort, _Queue())
        p._reactions = None
        p._now = lambda: T0
        from slack_cli_agent.guard.watch import format_watch_time, watch_next_check_at

        at = watch_next_check_at(None, T0, 600)
        shown = p.with_watch_eta("본문", False, "x", "r1", "", None, at)
        ctx = type("Ctx", (), {"channel": "C1", "thread_ts": "1.1", "ts": "1.1", "user": "U1"})()
        principal = type("P", (), {"trust": 0})()
        p._register_watch(ctx, principal, "x", __import__("pathlib").Path("."), "r1", None, at)

        assert saved["report_due_at"] == at == T0 + 600
        assert shown.endswith(f"> 다음 확인 : {format_watch_time(at, T0)} 까지")


class TestMigration:
    def test_column_is_added_and_old_rows_are_blank_value(self, tmp_path) -> None:
        path = tmp_path / "v15.db"
        conn = sqlite3.connect(path)
        for step in MIGRATIONS[:15]:
            for stmt in step[2]:
                conn.execute(stmt)
        conn.execute("PRAGMA user_version = 15")
        conn.execute(
            "INSERT INTO watch_jobs (channel, thread_ts, condition, created_at, done) "
            "VALUES ('C1', '1.1', 'x', 1.0, 0)"
        )
        conn.commit()
        conn.close()

        db = Database(path)
        db.migrate()
        row = db.connect().execute(
            "SELECT report_due_at, reports_sent, due_at FROM watch_jobs"
        ).fetchone()
        assert tuple(row) == (None, 0, None)
        assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION >= 16
