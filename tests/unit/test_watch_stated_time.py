"""A watch that names its check time is not checked, or given up on, before that time."""

from __future__ import annotations

from datetime import datetime
from typing import cast

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.engine.base import NO_DETAIL, EngineResponse
from slack_cli_agent.guard.watch import WATCH_STILL_TAG, stated_check_times
from slack_cli_agent.reliability.watchjobs import WatchJobQueue
from slack_cli_agent.reliability.watchresult import WatchOutcome, WatchResultReader
from slack_cli_agent.reliability.watchrunner import WatchJobChecker
from slack_cli_agent.storage.database import Database


def at(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=KST).timestamp()


class _Channels:
    def get(self, channel_id: str) -> None:
        return None


class _Publisher:
    def post(self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False) -> str:
        return "1.1"


class _Results:
    def __init__(self, outcome: WatchOutcome) -> None:
        self._outcome = outcome

    def read(self, run_id: str) -> WatchOutcome:
        return self._outcome

    def path_for(self, run_id: str) -> None:
        return None


def run_watch(
    database: Database, condition: str, start: str, end: str,
    outcome: WatchOutcome = WatchOutcome.UNKNOWN,
) -> tuple[list[float], list[str]]:
    """Ticks the checker every 5 minutes; the engine always answers "still". Returns checks and give-ups."""
    clock = [at(start)]
    queue = WatchJobQueue(database, now=lambda: clock[0])
    queue.enqueue("C1", "1.0", condition, run_id="r1")
    checks: list[float] = []
    given_up: list[str] = []

    def still(job: object, seen: WatchOutcome) -> EngineResponse:
        checks.append(clock[0])
        return EngineResponse(
            ok=True, body=WATCH_STILL_TAG, session_id=None, model_actual=None, elapsed=0.0,
            turns=None, usage=None, failure_reason=None, failure_detail=NO_DETAIL,
        )

    checker = WatchJobChecker(
        queue=queue, run_check=still, results=cast(WatchResultReader, _Results(outcome)),
        publisher=_Publisher(), channels=_Channels(), settings=RuntimeSettings(),
        notify_owner=given_up.append, now=lambda: clock[0],
    )
    while clock[0] < at(end):
        clock[0] += 300
        checker.check_once()
    return checks, given_up


@pytest.mark.parametrize("text, expected", [
    ("2026-12-22 09:00 에 결재 상태를 조회", ["2026-12-22 09:00"]),
    ("2026-12-23(수) 09:30 이후 사건을 조회", ["2026-12-23 09:30"]),
    ("2026-12-25 03:15 KST에 조회만 한다", ["2026-12-25 03:15"]),
    ("2026-12-22 16:50 KST 이전에 MERGED", []),
    ("2026-12-22 16:50 까지 끝나지 않으면 실패", []),
    ("2026-13-40 09:00 에 확인", []),
])
def test_only_a_time_to_look_counts(text: str, expected: list[str]) -> None:
    assert stated_check_times(text) == [at(x) for x in expected]


@pytest.mark.parametrize("outcome", [WatchOutcome.UNKNOWN, WatchOutcome.NOT_LAUNCHED])
def test_a_time_days_ahead_is_reached_without_spending_checks(
    database: Database, outcome: WatchOutcome,
) -> None:
    """The watch used all its checks the evening before, so the stated time was never looked at."""
    checks, given_up = run_watch(
        database, "2026-12-24 09:00 에 결재 상태를 조회", "2026-12-21 15:39", "2026-12-24 09:30",
        outcome=outcome,
    )
    assert checks[0] >= at("2026-12-24 09:00")
    assert given_up == []


def test_each_stated_time_gets_a_check(database: Database) -> None:
    checks, given_up = run_watch(
        database, "2026-12-25 00:20 에 머지를 확인하고, 2026-12-25 09:10 에 보고를 확인",
        "2026-12-25 00:03", "2026-12-25 09:20",
    )
    assert at("2026-12-25 00:20") <= checks[0] < at("2026-12-25 00:30")
    assert checks[1] >= at("2026-12-25 09:10")
    assert given_up == []


@pytest.mark.parametrize("outcome", [WatchOutcome.UNKNOWN, WatchOutcome.NOT_LAUNCHED])
def test_the_check_limit_still_ends_the_watch_after_its_time(
    database: Database, outcome: WatchOutcome,
) -> None:
    checks, given_up = run_watch(
        database, "2026-12-21 18:00 에 조회", "2026-12-21 17:00", "2026-12-22 18:00",
        outcome=outcome,
    )
    assert len(checks) == RuntimeSettings().watch_job_max_checks
    assert len(given_up) == 1


def test_finished_background_work_is_reported_before_the_stated_time(database: Database) -> None:
    checks, _ = run_watch(
        database, "2026-12-21 18:00 에 결과 파일을 확인", "2026-12-21 15:00", "2026-12-21 15:10",
        outcome=WatchOutcome.SUCCEEDED,
    )
    assert checks
