"""ReviewLedger keeps all three review kinds in one `reviews` table, told apart by `kind`."""

from __future__ import annotations

import pytest
from review_support import recorded

from slack_cli_agent.review.ledger import ReviewLedger, ReviewRecord
from slack_cli_agent.storage.database import Database


class 시계달린원장(ReviewLedger):
    """Carries its own clock so a test can push time forward."""

    def __init__(self, database: Database) -> None:
        self.시각 = 1000.0
        super().__init__(database, now=lambda: self.시각)


@pytest.fixture
def ledger(database) -> 시계달린원장:
    return 시계달린원장(database)


class Test중복방지:
    def test_등록전에는점검안된것이다(self, ledger: 시계달린원장) -> None:
        assert ledger.is_reviewed("postmortem", "C1", "111.1") is False

    def test_시작하면점검한것으로본다(self, ledger: 시계달린원장) -> None:
        ledger.begin("postmortem", "C1", "111.1", by="U1")
        assert ledger.is_reviewed("postmortem", "C1", "111.1") is True

    def test_완료해도점검한것이다(self, ledger: 시계달린원장) -> None:
        ledger.complete("postmortem", "C1", "111.1", by="U1", link="L", report="R")
        assert ledger.is_reviewed("postmortem", "C1", "111.1") is True

    def test_종류가다르면같은대상도별개다(self, ledger: 시계달린원장) -> None:
        """A finished postmortem must not count as a finished format review."""
        ledger.complete("postmortem", "C1", "111.1", by="U1")
        assert ledger.is_reviewed("format_review", "C1", "111.1") is False

    def test_채널이다르면같은ts도별개다(self, ledger: 시계달린원장) -> None:
        ledger.complete("postmortem", "C1", "111.1", by="U1")
        assert ledger.is_reviewed("postmortem", "C2", "111.1") is False


class Test중단된건의재시도:
    """A row stuck at "in progress" must become retryable once it goes stale.

    A restart mid-review leaves the row with neither `complete` nor `drop`; treating it as
    done made the retry reaction a no-op forever.
    """

    def test_진행중인건은아직막는다(self, ledger: 시계달린원장) -> None:
        """Running a review that is genuinely in flight twice posts two answers."""
        ledger.begin("postmortem", "C1", "111.1", by="U1")
        ledger.시각 += 60.0
        assert ledger.is_reviewed("postmortem", "C1", "111.1") is True

    def test_오래된진행은다시할수있다(self, ledger: 시계달린원장) -> None:
        ledger.begin("postmortem", "C1", "111.1", by="U1")
        ledger.시각 += ReviewLedger.DEFAULT_STALE_SEC + 1
        assert ledger.is_reviewed("postmortem", "C1", "111.1") is False

    def test_완료는시간이지나도막는다(self, ledger: 시계달린원장) -> None:
        """It already answered; re-reviewing it because it is old posts the same report again."""
        ledger.complete("postmortem", "C1", "111.1", by="U1", link="L", report="R")
        ledger.시각 += ReviewLedger.DEFAULT_STALE_SEC + 1
        assert ledger.is_reviewed("postmortem", "C1", "111.1") is True

    def test_기한은조립할때정한다(self, database) -> None:
        """Engine timeouts differ per bot, so this cannot be a fixed constant."""
        시각 = {"값": 1000.0}
        led = ReviewLedger(database, now=lambda: 시각["값"], stale_after_sec=10.0)
        led.begin("postmortem", "C1", "111.1", by="U1")
        시각["값"] += 11.0
        assert led.is_reviewed("postmortem", "C1", "111.1") is False


class Test재시도:
    def test_지우면다시점검안된것이된다(self, ledger: 시계달린원장) -> None:
        """Re-adding the reaction must let an interrupted review run again."""
        ledger.begin("postmortem", "C1", "111.1", by="U1")
        ledger.drop("postmortem", "C1", "111.1")
        assert ledger.is_reviewed("postmortem", "C1", "111.1") is False

    def test_없는것을지워도예외가안난다(self, ledger: 시계달린원장) -> None:
        ledger.drop("postmortem", "C1", "111.1")


class Test조회:
    def test_등록전에는None이다(self, ledger: 시계달린원장) -> None:
        assert ledger.find("postmortem", "C1", "111.1") is None

    def test_시작상태를읽는다(self, ledger: 시계달린원장) -> None:
        ledger.begin("postmortem", "C1", "111.1", by="U1")
        rec = recorded(ledger, "postmortem", "C1", "111.1")
        assert rec == ReviewRecord(status="진행", by="U1")

    def test_완료상태를읽는다(self, ledger: 시계달린원장) -> None:
        ledger.complete("format_review", "C1", "111.1", by="U2", link="L1", report="R1")
        rec = recorded(ledger, "format_review", "C1", "111.1")
        assert rec == ReviewRecord(status="완료", by="U2", link="L1", report="R1")

    def test_완료가시작을덮는다(self, ledger: 시계달린원장) -> None:
        """One (kind, channel, target_ts) keeps only its latest state."""
        ledger.begin("postmortem", "C1", "111.1", by="U1")
        ledger.complete("postmortem", "C1", "111.1", by="U1", link="L", report="R")
        rec = recorded(ledger, "postmortem", "C1", "111.1")
        assert rec.status == "완료"

    def test_깨진값이면빈상태로본다(self, database, ledger: 시계달린원장) -> None:
        """A hand-edited or older row may not hold JSON at all."""
        ledger.begin("postmortem", "C1", "111.1", by="U1")
        database.connect().execute(
            "UPDATE reviews SET result = '{망가짐' WHERE kind='postmortem'"
        )
        rec = recorded(ledger, "postmortem", "C1", "111.1")
        assert rec == ReviewRecord(status="")


class Test중단된_점검_찾기:
    """A restart kills the running review and leaves only the in-progress row.

    Retry is no longer blocked, but the user still waits without knowing it died, so the dead
    rows must be findable before anyone can be told.
    """

    def _원장(self, database, 시각: dict) -> ReviewLedger:
        return ReviewLedger(database, now=lambda: 시각["값"], stale_after_sec=100.0)

    def test_기한을_넘긴_진행_행을_돌려준다(self, database) -> None:
        시각 = {"값": 1000.0}
        led = self._원장(database, 시각)
        led.begin("postmortem", "C1", "111.1", by="U1")
        시각["값"] = 1101.0
        중단 = led.stale_in_progress()
        assert [(s.kind, s.channel, s.target_ts, s.record.by) for s in 중단] == [
            ("postmortem", "C1", "111.1", "U1")
        ]

    def test_아직_기한_안인_진행_행은_빼놓는다(self, database) -> None:
        """Reporting a still-running review as dead would be a false alarm."""
        시각 = {"값": 1000.0}
        led = self._원장(database, 시각)
        led.begin("postmortem", "C1", "111.1", by="U1")
        시각["값"] = 1099.0
        assert led.stale_in_progress() == []

    def test_완료_행은_아무리_오래돼도_안_나온다(self, database) -> None:
        시각 = {"값": 1000.0}
        led = self._원장(database, 시각)
        led.complete("postmortem", "C1", "111.1", by="U1")
        시각["값"] = 99999.0
        assert led.stale_in_progress() == []

    def test_중단_시각을_함께_돌려준다(self, database) -> None:
        """The alert has to say since when it has been stuck."""
        시각 = {"값": 1000.0}
        led = self._원장(database, 시각)
        led.begin("debug_trace", "C1", "111.1", by="U1")
        시각["값"] = 1200.0
        assert led.stale_in_progress()[0].at == 1000.0
