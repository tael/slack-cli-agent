"""A watch past its promised next-check time posts an interim note instead of staying silent."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.pipeline import RequestPipeline
from slack_cli_agent.engine.base import NO_DETAIL, EngineResponse
from slack_cli_agent.guard.watch import WATCH_STILL_TAG
from slack_cli_agent.reliability.watchjobs import WatchJobQueue
from slack_cli_agent.reliability.watchresult import WatchOutcome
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
        results=_Results(outcome),
        publisher=publisher,
        channels=_Channels(),
        settings=RuntimeSettings().override({}),
        now=lambda: clock.now,
    )


def _job(queue: WatchJobQueue):
    return queue._fetch_one("SELECT * FROM watch_jobs ORDER BY id DESC")


class Test중간보고:
    def test_still이고_기한이_지나면_한번_게시하고_기한을_민다(self, queue, clock) -> None:
        queue.enqueue("C1", "1.1", "배포 확인\n둘째 줄", report_due_at=T0 + 600)
        pub = _Publisher()
        c = _checker(queue, clock, pub, response=_still("- 미충족 : 프로세스 B 가 아직 안 뜸"))
        clock.now = T0 + 700
        c.check_once()

        assert len(pub.posts) == 1
        text = pub.posts[0][2]
        assert text.startswith("진행 중입니다. 지켜보던 작업이 약속한 확인 시각까지 끝나지 않았습니다.")
        assert "배포 확인" not in text
        assert "미충족 : 프로세스 B 가 아직 안 뜸" in text
        assert "다음 확인은 " in text and text.endswith(" 입니다.")
        assert WATCH_STILL_TAG not in text
        row = _job(queue)
        assert row["report_due_at"] == T0 + 700 + 1800
        assert row["reports_sent"] == 1
        assert row["done"] == 0
        assert row["due_at"] is None

    def test_뽑을_조건이_없으면_그_줄을_생략한다(self, queue, clock) -> None:
        queue.enqueue("C1", "1.1", "배포 확인", report_due_at=T0)
        pub = _Publisher()
        _checker(queue, clock, pub).check_once()
        clock.now = T0 + 400
        _checker(queue, clock, pub).check_once()

        assert len(pub.posts) == 1
        assert "미충족" not in pub.posts[0][2]

    def test_기한_전에는_게시하지_않는다(self, queue, clock) -> None:
        queue.enqueue("C1", "1.1", "배포 확인", report_due_at=T0 + 5000)
        pub = _Publisher()
        clock.now = T0 + 400
        _checker(queue, clock, pub).check_once()

        assert pub.posts == []
        assert _job(queue)["reports_sent"] == 0

    def test_기한이_없는_옛_행은_게시하지_않는다(self, queue, clock) -> None:
        queue.enqueue("C1", "1.1", "배포 확인")
        pub = _Publisher()
        clock.now = T0 + 400
        _checker(queue, clock, pub).check_once()

        assert pub.posts == []

    def test_세번까지만_게시한다(self, queue, clock) -> None:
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

    def test_running도_기한이_지나면_엔진을_부르지_않고_게시한다(self, queue, clock) -> None:
        queue.enqueue("C1", "1.1", "배포 확인", report_due_at=T0 + 100, run_id="r1")
        pub = _Publisher()
        calls: list[Any] = []

        def run_check(job, outcome):
            calls.append(job)
            return _still()

        c = WatchJobChecker(
            queue=queue, run_check=run_check, results=_Results(WatchOutcome.RUNNING),
            publisher=pub, channels=_Channels(), settings=RuntimeSettings().override({}),
            now=lambda: clock.now,
        )
        clock.now = T0 + 400
        c.check_once()

        assert calls == []
        assert len(pub.posts) == 1
        assert _job(queue)["checks"] == 0


class Test등록값:
    def test_enqueue가_report_due_at을_저장한다(self, queue) -> None:
        queue.enqueue("C1", "1.1", "배포 확인", due_at=None, report_due_at=T0 + 600)
        row = _job(queue)
        assert row["report_due_at"] == T0 + 600
        assert row["due_at"] is None

    def test_안내_시각과_저장_시각이_같다(self) -> None:
        saved: dict[str, Any] = {}

        class _Queue:
            def enqueue(self, *args, **kwargs):
                saved.update(kwargs)
                return 1

        p = RequestPipeline.__new__(RequestPipeline)
        p._watch_eta_sec = 600
        p._watch_queue = _Queue()
        p._now = lambda: T0
        from slack_cli_agent.guard.watch import format_watch_time, watch_next_check_at

        at = watch_next_check_at(None, T0, 600)
        shown = p._with_watch_eta("본문", False, "x", "r1", "", None, at)
        ctx = type("Ctx", (), {"channel": "C1", "thread_ts": "1.1", "ts": "1.1", "user": "U1"})()
        principal = type("P", (), {"trust": 0})()
        p._register_watch(ctx, principal, "x", __import__("pathlib").Path("."), "r1", None, at)

        assert saved["report_due_at"] == at == T0 + 600
        assert shown.endswith(f"> 다음 확인 : {format_watch_time(at, T0)} 까지")


class Test마이그레이션:
    def test_컬럼이_더해지고_옛_행은_빈_값이다(self, tmp_path) -> None:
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
