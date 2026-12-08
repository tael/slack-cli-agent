"""ReviewLedger keeps all three review kinds in one `reviews` table, told apart by `kind`."""

from __future__ import annotations

import pytest
from review_support import recorded

from slack_cli_agent.review.ledger import ReviewLedger, ReviewRecord
from slack_cli_agent.storage.database import Database


class clocked_ledger(ReviewLedger):
    """Carries its own clock so a test can push time forward."""

    def __init__(self, database: Database) -> None:
        self.clock_time = 1000.0
        super().__init__(database, now=lambda: self.clock_time)


@pytest.fixture
def ledger(database) -> clocked_ledger:
    return clocked_ledger(database)


class TestDuplicatePrevention:
    def test_before_registration_it_counts_as_unchecked(self, ledger: clocked_ledger) -> None:
        assert ledger.is_reviewed("postmortem", "C1", "111.1") is False

    def test_start_counts_as_checked(self, ledger: clocked_ledger) -> None:
        ledger.begin("postmortem", "C1", "111.1", by="U1")
        assert ledger.is_reviewed("postmortem", "C1", "111.1") is True

    def test_checked_even_when_done(self, ledger: clocked_ledger) -> None:
        ledger.complete("postmortem", "C1", "111.1", by="U1", link="L", report="R")
        assert ledger.is_reviewed("postmortem", "C1", "111.1") is True

    def test_with_different_categories_the_same_target_is_also_separate(self, ledger: clocked_ledger) -> None:
        """A finished postmortem must not count as a finished format review."""
        ledger.complete("postmortem", "C1", "111.1", by="U1")
        assert ledger.is_reviewed("format_review", "C1", "111.1") is False

    def test_same_ts_across_different_channels_is_separate(self, ledger: clocked_ledger) -> None:
        ledger.complete("postmortem", "C1", "111.1", by="U1")
        assert ledger.is_reviewed("postmortem", "C2", "111.1") is False


class TestRetryOfInterruptedItems:
    """A row stuck at "in progress" must become retryable once it goes stale.

    A restart mid-review leaves the row with neither `complete` nor `drop`; treating it as
    done made the retry reaction a no-op forever.
    """

    def test_an_in_progress_item_is_still_blocked(self, ledger: clocked_ledger) -> None:
        """Running a review that is genuinely in flight twice posts two answers."""
        ledger.begin("postmortem", "C1", "111.1", by="U1")
        ledger.clock_time += 60.0
        assert ledger.is_reviewed("postmortem", "C1", "111.1") is True

    def test_stale_progress_can_be_redone(self, ledger: clocked_ledger) -> None:
        ledger.begin("postmortem", "C1", "111.1", by="U1")
        ledger.clock_time += ReviewLedger.DEFAULT_STALE_SEC + 1
        assert ledger.is_reviewed("postmortem", "C1", "111.1") is False

    def test_done_blocks_even_after_time_passes(self, ledger: clocked_ledger) -> None:
        """It already answered; re-reviewing it because it is old posts the same report again."""
        ledger.complete("postmortem", "C1", "111.1", by="U1", link="L", report="R")
        ledger.clock_time += ReviewLedger.DEFAULT_STALE_SEC + 1
        assert ledger.is_reviewed("postmortem", "C1", "111.1") is True

    def test_deadline_is_set_at_assembly_time(self, database) -> None:
        """Engine timeouts differ per bot, so this cannot be a fixed constant."""
        clock_time = {"값": 1000.0}
        led = ReviewLedger(database, now=lambda: clock_time["값"], stale_after_sec=10.0)
        led.begin("postmortem", "C1", "111.1", by="U1")
        clock_time["값"] += 11.0
        assert led.is_reviewed("postmortem", "C1", "111.1") is False


class TestRetry:
    def test_deleting_makes_it_an_unreviewed_item_again(self, ledger: clocked_ledger) -> None:
        """Re-adding the reaction must let an interrupted review run again."""
        ledger.begin("postmortem", "C1", "111.1", by="U1")
        ledger.drop("postmortem", "C1", "111.1")
        assert ledger.is_reviewed("postmortem", "C1", "111.1") is False

    def test_deleting_missing_thing_raises_no_exception(self, ledger: clocked_ledger) -> None:
        ledger.drop("postmortem", "C1", "111.1")


class TestLookup:
    def test_before_registration_it_is_none(self, ledger: clocked_ledger) -> None:
        assert ledger.find("postmortem", "C1", "111.1") is None

    def test_reads_start_state(self, ledger: clocked_ledger) -> None:
        ledger.begin("postmortem", "C1", "111.1", by="U1")
        rec = recorded(ledger, "postmortem", "C1", "111.1")
        assert rec == ReviewRecord(status="진행", by="U1")

    def test_reads_done_state(self, ledger: clocked_ledger) -> None:
        ledger.complete("format_review", "C1", "111.1", by="U2", link="L1", report="R1")
        rec = recorded(ledger, "format_review", "C1", "111.1")
        assert rec == ReviewRecord(status="완료", by="U2", link="L1", report="R1")

    def test_done_overrides_start(self, ledger: clocked_ledger) -> None:
        """One (kind, channel, target_ts) keeps only its latest state."""
        ledger.begin("postmortem", "C1", "111.1", by="U1")
        ledger.complete("postmortem", "C1", "111.1", by="U1", link="L", report="R")
        rec = recorded(ledger, "postmortem", "C1", "111.1")
        assert rec.status == "완료"

    def test_a_broken_value_is_read_as_an_empty_state_compact(self, database, ledger: clocked_ledger) -> None:
        """A hand-edited or older row may not hold JSON at all."""
        ledger.begin("postmortem", "C1", "111.1", by="U1")
        database.connect().execute(
            "UPDATE reviews SET result = '{망가짐' WHERE kind='postmortem'"
        )
        rec = recorded(ledger, "postmortem", "C1", "111.1")
        assert rec == ReviewRecord(status="")


class TestFindingInterruptedChecks:
    """A restart kills the running review and leaves only the in-progress row.

    Retry is no longer blocked, but the user still waits without knowing it died, so the dead
    rows must be findable before anyone can be told.
    """

    def _ledger(self, database, clock_time: dict) -> ReviewLedger:
        return ReviewLedger(database, now=lambda: clock_time["값"], stale_after_sec=100.0)

    def test_returns_progress_rows_past_their_deadline(self, database) -> None:
        clock_time = {"값": 1000.0}
        led = self._ledger(database, clock_time)
        led.begin("postmortem", "C1", "111.1", by="U1")
        clock_time["값"] = 1101.0
        interruption = led.stale_in_progress()
        assert [(s.kind, s.channel, s.target_ts, s.record.by) for s in interruption] == [
            ("postmortem", "C1", "111.1", "U1")
        ]

    def test_progress_row_still_within_deadline_is_left_out(self, database) -> None:
        """Reporting a still-running review as dead would be a false alarm."""
        clock_time = {"값": 1000.0}
        led = self._ledger(database, clock_time)
        led.begin("postmortem", "C1", "111.1", by="U1")
        clock_time["값"] = 1099.0
        assert led.stale_in_progress() == []

    def test_done_row_never_comes_out_however_old(self, database) -> None:
        clock_time = {"값": 1000.0}
        led = self._ledger(database, clock_time)
        led.complete("postmortem", "C1", "111.1", by="U1")
        clock_time["값"] = 99999.0
        assert led.stale_in_progress() == []

    def test_the_interruption_clock_time_is_returned_together(self, database) -> None:
        """The alert has to say since when it has been stuck."""
        clock_time = {"값": 1000.0}
        led = self._ledger(database, clock_time)
        led.begin("debug_trace", "C1", "111.1", by="U1")
        clock_time["값"] = 1200.0
        assert led.stale_in_progress()[0].at == 1000.0
