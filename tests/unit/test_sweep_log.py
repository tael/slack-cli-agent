"""Sweep jobs log each run even when nothing was deleted, so a quiet log can be
told apart from a job that never runs.
"""

from __future__ import annotations

import logging

import pytest

from slack_cli_agent.core.sweeplog import SweepLog


class TestSweepLog:
    def test_when_something_was_deleted_the_count_is_recorded(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO):
            SweepLog("끝난 작업").record(3)
        assert any("끝난 작업" in r.getMessage() and "3" in r.getMessage() for r in caplog.records)

    def test_zero_count_is_also_kept(self, caplog: pytest.LogCaptureFixture) -> None:
        """Without this, a quiet log cannot be told apart as normal or broken."""
        with caplog.at_level(logging.INFO):
            SweepLog("첨부").record(0)
        assert any("첨부" in r.getMessage() and "0" in r.getMessage() for r in caplog.records)

    def test_consecutive_zero_count_records_which_round_number_too(self, caplog: pytest.LogCaptureFixture) -> None:
        """If the same line only repeats, the last run time cannot be read from the log."""
        sweep = SweepLog("첨부")
        with caplog.at_level(logging.INFO):
            sweep.record(0)
            sweep.record(0)
            sweep.record(0)
        message = [r.getMessage() for r in caplog.records]
        assert len(message) == 3
        assert "3회" in message[-1]

    def test_after_deleting_the_consecutive_count_starts_again(self, caplog: pytest.LogCaptureFixture) -> None:
        sweep = SweepLog("첨부")
        sweep.record(0)
        sweep.record(0)
        sweep.record(5)
        with caplog.at_level(logging.INFO):
            sweep.record(0)
        assert "1회" in caplog.records[-1].getMessage()

    def test_also_records_the_cumulative_deletion_count(self, caplog: pytest.LogCaptureFixture) -> None:
        """One line alone shows whether this process has actually deleted anything while alive."""
        sweep = SweepLog("끝난 작업")
        sweep.record(2)
        with caplog.at_level(logging.INFO):
            sweep.record(3)
        assert "누적 5" in caplog.records[-1].getMessage()
