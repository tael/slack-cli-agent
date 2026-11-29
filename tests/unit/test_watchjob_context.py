"""Watch queue preserves the context captured at enqueue time."""

from __future__ import annotations

import json

import pytest

from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.reliability.watchjobs import WatchJobQueue
from slack_cli_agent.storage.database import Database


class 시계달린큐(WatchJobQueue):
    """Subclass, not an instance attribute: the real queue has no clock dict to override."""

    def __init__(self, database: Database) -> None:
        self.시각 = {"값": 1000.0}
        super().__init__(database, now=lambda: self.시각["값"])


@pytest.fixture
def 큐(database: Database) -> 시계달린큐:
    return 시계달린큐(database)


class Test등록맥락보존:
    def test_표식대상메시지가되돌아온다(self, 큐) -> None:
        """Removing the watch reaction on completion needs the message ts."""
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        작업 = 큐.due(now=2000.0, min_gap=0.0)[0]
        assert 작업.msg_ts == "222.2"

    def test_권한맥락이되돌아온다(self, 큐) -> None:
        """The trust the follow-up prompt runs under is fixed at enqueue time."""
        큐.enqueue("C1", "111.1", "배포 확인", trust=TrustLevel.OWNER)
        작업 = 큐.due(now=2000.0, min_gap=0.0)[0]
        assert 작업.trust is TrustLevel.OWNER

    def test_기본권한은일반이다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        작업 = 큐.due(now=2000.0, min_gap=0.0)[0]
        assert 작업.trust is TrustLevel.GENERAL
        assert 작업.msg_ts == ""

    def test_플러그인값이왕복한다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", extra={"org_admin": True})
        작업 = 큐.due(now=2000.0, min_gap=0.0)[0]
        assert 작업.extra == {"org_admin": True}

    def test_extra가깨져있어도조회가죽지않는다(self, database, 큐) -> None:
        """Hand-edited or legacy rows can hold a value that is not JSON."""
        큐.enqueue("C1", "111.1", "배포 확인")
        database.connect().execute("UPDATE watch_jobs SET extra = '{망가짐'")
        작업 = 큐.due(now=2000.0, min_gap=0.0)[0]
        assert 작업.extra == {}

    def test_만료조회도같은맥락을준다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2", trust=TrustLevel.TRUSTED)
        작업 = 큐.expired(now=99999.0, max_age=10.0)[0]
        assert (작업.msg_ts, 작업.trust) == ("222.2", TrustLevel.TRUSTED)


class Test확인횟수:
    def test_등록직후는0이다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인")
        assert 큐.due(now=2000.0, min_gap=0.0)[0].checks == 0

    def test_확인할때마다증가한다(self, 큐) -> None:
        """A check cap is only enforceable if the count survives in the row."""
        작업_id = 큐.enqueue("C1", "111.1", "배포 확인")
        큐.mark_checked(작업_id, at=1100.0)
        큐.mark_checked(작업_id, at=1200.0)
        assert 큐.due(now=2000.0, min_gap=0.0)[0].checks == 2

    def test_상한을넘으면확인대상에서빠진다(self, 큐) -> None:
        """Stops a job that never finishes from calling the engine forever."""
        작업_id = 큐.enqueue("C1", "111.1", "배포 확인")
        for 회차 in range(3):
            큐.mark_checked(작업_id, at=1100.0 + 회차)
        assert 큐.due(now=2000.0, min_gap=0.0, max_checks=3) == []
        assert len(큐.due(now=2000.0, min_gap=0.0, max_checks=4)) == 1

    def test_상한을안주면제한이없다(self, 큐) -> None:
        작업_id = 큐.enqueue("C1", "111.1", "배포 확인")
        for 회차 in range(50):
            큐.mark_checked(작업_id, at=1100.0 + 회차)
        assert len(큐.due(now=2000.0, min_gap=0.0)) == 1

    def test_상한초과건은만료조회에나온다(self, 큐) -> None:
        """Dropped from due(), it would be abandoned if expired() did not surface it."""
        작업_id = 큐.enqueue("C1", "111.1", "배포 확인")
        for 회차 in range(3):
            큐.mark_checked(작업_id, at=1100.0 + 회차)
        포기 = 큐.expired(now=1200.0, max_age=99999.0, max_checks=3)
        assert [작업.id for 작업 in 포기] == [작업_id]

    def test_완료건은상한초과여도만료에안나온다(self, 큐) -> None:
        작업_id = 큐.enqueue("C1", "111.1", "배포 확인")
        for 회차 in range(3):
            큐.mark_checked(작업_id, at=1100.0 + 회차)
        큐.mark_done(작업_id)
        assert 큐.expired(now=1200.0, max_age=99999.0, max_checks=3) == []


class Test직렬화:
    def test_extra는JSON으로저장된다(self, database, 큐) -> None:
        """Plugins read this column from outside the queue, so the format is fixed."""
        큐.enqueue("C1", "111.1", "배포 확인", extra={"팀": "인프라"})
        값 = database.connect().execute("SELECT extra FROM watch_jobs").fetchone()["extra"]
        assert json.loads(값) == {"팀": "인프라"}

    def test_extra가없으면빈문자열이다(self, database, 큐) -> None:
        """Writing '{}' for an empty dict would be indistinguishable from never set."""
        큐.enqueue("C1", "111.1", "배포 확인")
        값 = database.connect().execute("SELECT extra FROM watch_jobs").fetchone()["extra"]
        assert 값 == ""


class Test실행자리보존:
    """The check turn runs much later in another process; if the channel workdir changed
    meanwhile, a recomputed path has no result file. Keep the absolute path from enqueue.
    """

    def test_등록한_자리가_되돌아온다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "배포 확인", workdir="/Users/Shared/bot-work")
        작업 = 큐.due(now=2000.0, min_gap=0.0)[0]
        assert 작업.workdir == "/Users/Shared/bot-work"

    def test_안_주면_비어_있다(self, 큐) -> None:
        """Legacy rows lack this value; empty means the caller falls back to its default."""
        큐.enqueue("C1", "111.1", "배포 확인")
        작업 = 큐.due(now=2000.0, min_gap=0.0)[0]
        assert 작업.workdir == ""

    def test_결과_파일_이름이_되돌아온다(self, 큐) -> None:
        """Watches sharing one result file would interleave output and complete wrongly."""
        큐.enqueue("C1", "111.1", "배포 확인", run_id="9f3a2b")
        작업 = 큐.due(now=2000.0, min_gap=0.0)[0]
        assert 작업.run_id == "9f3a2b"

    def test_작업마다_받은_이름이_따로_보존된다(self, 큐) -> None:
        큐.enqueue("C1", "111.1", "첫째", run_id="aaa")
        큐.enqueue("C1", "222.2", "둘째", run_id="bbb")
        이름들 = {j.run_id for j in 큐.due(now=2000.0, min_gap=0.0)}
        assert 이름들 == {"aaa", "bbb"}
