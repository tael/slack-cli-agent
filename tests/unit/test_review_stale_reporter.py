"""Reports interrupted reviews to the report channel.

When a restart kills a review, only the in-progress row stays in the ledger and
nothing else marks it. Sweep and report them, then delete the reported rows so they
do not reappear on the next pass.
"""

from __future__ import annotations

import pytest

from slack_cli_agent.review.ledger import ReviewLedger
from slack_cli_agent.review.stale_reporter import StaleReviewReporter


class _post:
    def __init__(self, failure: bool = False) -> None:
        self.sent_item: list[tuple[str, str | None, str, bool]] = []
        self._failure = failure

    def post(self, channel: str, thread_ts: str | None, text: str, *, rich: bool) -> str | None:
        self.sent_item.append((channel, thread_ts, text, rich))
        return None if self._failure else "1.0"


@pytest.fixture
def clock_time() -> dict[str, float]:
    return {"값": 1000.0}


@pytest.fixture
def ledger(database, clock_time) -> ReviewLedger:
    return ReviewLedger(database, now=lambda: clock_time["값"], stale_after_sec=100.0)


def _reporter(ledger, fake_poster, channel: str = "CTROUBLE") -> StaleReviewReporter:
    return StaleReviewReporter(ledger, fake_poster, channel)


def test_an_interrupted_review_is_notified_to_the_report_channel(ledger, clock_time) -> None:
    ledger.begin("postmortem", "C1", "111.1", by="U1")
    clock_time["값"] = 1200.0
    fake_poster = _post()
    _reporter(ledger, fake_poster).sweep()
    assert len(fake_poster.sent_item) == 1
    channel, thread_ts, body, _ = fake_poster.sent_item[0]
    assert (channel, thread_ts) == ("CTROUBLE", None)
    assert "C1" in body and "111.1" in body


def test_notified_row_is_deleted_and_absent_next_round(ledger, clock_time) -> None:
    ledger.begin("postmortem", "C1", "111.1", by="U1")
    clock_time["값"] = 1200.0
    fake_poster = _post()
    reporter = _reporter(ledger, fake_poster)
    reporter.sweep()
    reporter.sweep()
    assert len(fake_poster.sent_item) == 1
    assert ledger.find("postmortem", "C1", "111.1") is None


def test_post_failure_leaves_row(ledger, clock_time) -> None:
    """Deleting the row and then failing to report leaves nobody ever knowing about that review."""
    ledger.begin("postmortem", "C1", "111.1", by="U1")
    clock_time["값"] = 1200.0
    reporter = _reporter(ledger, _post(failure=True))
    reporter.sweep()
    assert ledger.find("postmortem", "C1", "111.1") is not None


def test_does_not_notify_about_a_check_in_progress(ledger, clock_time) -> None:
    ledger.begin("postmortem", "C1", "111.1", by="U1")
    clock_time["값"] = 1050.0
    fake_poster = _post()
    _reporter(ledger, fake_poster).sweep()
    assert fake_poster.sent_item == []


def test_if_the_report_channel_is_empty_it_does_nothing(ledger, clock_time) -> None:
    """An unset channel is a valid setting; do not delete the row."""
    ledger.begin("postmortem", "C1", "111.1", by="U1")
    clock_time["값"] = 1200.0
    fake_poster = _post()
    _reporter(ledger, fake_poster, channel="").sweep()
    assert fake_poster.sent_item == []
    assert ledger.find("postmortem", "C1", "111.1") is not None


def test_post_raising_exception_does_not_stop_iteration(ledger, clock_time) -> None:
    """If one item blocks, the other interrupted items are never reported either."""

    class _raised(_post):
        def post(self, channel, thread_ts, text, *, rich):  # type: ignore[no-untyped-def]
            if "111.1" in text:
                raise RuntimeError("슬랙 오류")
            return super().post(channel, thread_ts, text, rich=rich)

    ledger.begin("postmortem", "C1", "111.1", by="U1")
    ledger.begin("postmortem", "C1", "222.2", by="U2")
    clock_time["값"] = 1200.0
    fake_poster = _raised()
    _reporter(ledger, fake_poster).sweep()
    assert [t[2] for t in fake_poster.sent_item if "222.2" in t[2]]
    assert ledger.find("postmortem", "C1", "111.1") is not None
    assert ledger.find("postmortem", "C1", "222.2") is None
