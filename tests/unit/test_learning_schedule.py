from __future__ import annotations

from datetime import UTC, datetime

from slack_cli_agent.core.timezones import KST
from slack_cli_agent.learning.schedule import DailyBatchSchedule


def _clock(text: str):
    moment = datetime.fromisoformat(text).replace(tzinfo=KST)
    return lambda: moment


def test_does_not_return_today_before_baseline_time():
    """Learning the day from records up to that time would miss later conversations."""
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-14 21:59"), run_hour=22, is_done=lambda day: day == "2026-09-13"
    )
    assert schedule.due_day() is None


def test_returns_today_after_baseline_time():
    schedule = DailyBatchSchedule(clock=_clock("2026-09-14 22:00"), run_hour=22, is_done=lambda day: False)
    assert schedule.due_day() == "2026-09-14"


def test_does_not_run_again_on_day_already_finished():
    done = {"2026-09-14", "2026-09-13"}
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-14 23:30"), run_hour=22, is_done=lambda day: day in done
    )
    assert schedule.due_day() is None


def test_returns_previous_day_before_baseline_time_if_previous_day_not_finished():
    """If the process was down overnight, that day's batch would be skipped entirely."""
    done = {"2026-09-12"}
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-14 09:00"), run_hour=22, is_done=lambda day: day in done
    )
    assert schedule.due_day() == "2026-09-13"


def test_no_day_to_run_when_yesterday_is_done_and_today_is_before_the_baseline_clock_time():
    done = {"2026-09-13"}
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-14 09:00"), run_hour=22, is_done=lambda day: day in done
    )
    assert schedule.due_day() is None


def test_does_not_go_back_as_far_as_two_days_ago():
    """Unbounded catch-up would refill knowledge from stale records."""
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-14 09:00"), run_hour=22, is_done=lambda day: day == "2026-09-13"
    )
    assert schedule.due_day() is None


def test_today_comes_first():
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-14 22:10"), run_hour=22, is_done=lambda day: False
    )
    assert schedule.due_day() == "2026-09-14"


def test_rejects_baseline_time_out_of_scope():
    """Hour 25 never arrives; accepting it makes a batch that silently never runs."""
    for hour in (-1, 24):
        try:
            DailyBatchSchedule(clock=_clock("2026-09-14 10:00"), run_hour=hour, is_done=lambda day: True)
        except ValueError:
            continue
        raise AssertionError(f"{hour} 를 받아들였다")


def test_a_day_left_unfinished_becomes_a_candidate_again_after_two_days():
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-16 23:30"), run_hour=22,
        is_done=lambda day: day != "2026-09-14",
        unsettled_days=lambda: ("2026-09-14",),
    )
    assert schedule.due_day() == "2026-09-14"


def test_even_with_unfinished_ones_today_comes_first():
    """An old unfinished date must not push today out, or today's records are delayed."""
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-16 23:30"), run_hour=22, is_done=lambda day: False,
        unsettled_days=lambda: ("2026-09-14",),
    )
    assert schedule.due_day() == "2026-09-16"


def test_when_nothing_is_unfinished_it_is_the_same_as_before():
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-16 23:30"), run_hour=22,
        is_done=lambda day: True, unsettled_days=lambda: (),
    )
    assert schedule.due_day() is None

class TestPendingDaysYieldTheirTurn:
    def schedule(self, *, waiting: set[str], unsettled: tuple[str, ...]) -> DailyBatchSchedule:
        return DailyBatchSchedule(
            clock=lambda: datetime(2026, 9, 16, 5, 0, tzinfo=UTC),
            run_hour=4,
            is_done=lambda day: False,
            unsettled_days=lambda: unsettled,
            is_waiting=lambda day, now: day in waiting,
        )

    def test_today_in_standby_iterates_over_unfinished_dates(self) -> None:
        schedule = self.schedule(waiting={"2026-09-16", "2026-09-15"}, unsettled=("2026-09-10",))
        assert schedule.due_day() == "2026-09-10"

    def test_no_day_to_run_when_all_are_standby(self) -> None:
        schedule = self.schedule(waiting={"2026-09-16", "2026-09-15", "2026-09-10"}, unsettled=("2026-09-10",))
        assert schedule.due_day() is None

    def test_if_not_standby_today_comes_first(self) -> None:
        schedule = self.schedule(waiting=set(), unsettled=("2026-09-10",))
        assert schedule.due_day() == "2026-09-16"
