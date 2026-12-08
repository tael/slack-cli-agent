from __future__ import annotations

from datetime import UTC, datetime

from slack_cli_agent.core.timezones import KST
from slack_cli_agent.learning.schedule import DailyBatchSchedule


def _clock(text: str):
    moment = datetime.fromisoformat(text).replace(tzinfo=KST)
    return lambda: moment


def test_기준_시각_전에는_오늘을_돌리지_않는다():
    """Learning the day from records up to that time would miss later conversations."""
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-14 21:59"), run_hour=22, is_done=lambda day: day == "2026-09-13"
    )
    assert schedule.due_day() is None


def test_기준_시각_이후에는_오늘을_돌린다():
    schedule = DailyBatchSchedule(clock=_clock("2026-09-14 22:00"), run_hour=22, is_done=lambda day: False)
    assert schedule.due_day() == "2026-09-14"


def test_이미_끝낸_날은_다시_돌리지_않는다():
    done = {"2026-09-14", "2026-09-13"}
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-14 23:30"), run_hour=22, is_done=lambda day: day in done
    )
    assert schedule.due_day() is None


def test_기준_시각_전이라도_전날이_안_끝났으면_전날을_돌린다():
    """If the process was down overnight, that day's batch would be skipped entirely."""
    done = {"2026-09-12"}
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-14 09:00"), run_hour=22, is_done=lambda day: day in done
    )
    assert schedule.due_day() == "2026-09-13"


def test_전날이_끝났고_오늘은_기준_시각_전이면_돌릴_날이_없다():
    done = {"2026-09-13"}
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-14 09:00"), run_hour=22, is_done=lambda day: day in done
    )
    assert schedule.due_day() is None


def test_이틀_전까지_거슬러_올라가지_않는다():
    """Unbounded catch-up would refill knowledge from stale records."""
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-14 09:00"), run_hour=22, is_done=lambda day: day == "2026-09-13"
    )
    assert schedule.due_day() is None


def test_오늘이_먼저다():
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-14 22:10"), run_hour=22, is_done=lambda day: False
    )
    assert schedule.due_day() == "2026-09-14"


def test_기준_시각이_범위_밖이면_거부한다():
    """Hour 25 never arrives; accepting it makes a batch that silently never runs."""
    for hour in (-1, 24):
        try:
            DailyBatchSchedule(clock=_clock("2026-09-14 10:00"), run_hour=hour, is_done=lambda day: True)
        except ValueError:
            continue
        raise AssertionError(f"{hour} 를 받아들였다")


def test_미완료로_남은_날은_이틀이_지나도_다시_후보가_된다():
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-16 23:30"), run_hour=22,
        is_done=lambda day: day != "2026-09-14",
        unsettled_days=lambda: ("2026-09-14",),
    )
    assert schedule.due_day() == "2026-09-14"


def test_미완료가_있어도_오늘이_먼저다():
    """An old unfinished date must not push today out, or today's records are delayed."""
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-16 23:30"), run_hour=22, is_done=lambda day: False,
        unsettled_days=lambda: ("2026-09-14",),
    )
    assert schedule.due_day() == "2026-09-16"


def test_미완료가_없으면_지금까지와_같다():
    schedule = DailyBatchSchedule(
        clock=_clock("2026-09-16 23:30"), run_hour=22,
        is_done=lambda day: True, unsettled_days=lambda: (),
    )
    assert schedule.due_day() is None

class Test대기_중인_날은_순서를_넘긴다:
    def 일정(self, *, waiting: set[str], unsettled: tuple[str, ...]) -> DailyBatchSchedule:
        return DailyBatchSchedule(
            clock=lambda: datetime(2026, 9, 16, 5, 0, tzinfo=UTC),
            run_hour=4,
            is_done=lambda day: False,
            unsettled_days=lambda: unsettled,
            is_waiting=lambda day, now: day in waiting,
        )

    def test_오늘이_대기_중이면_미완료_날짜를_돈다(self) -> None:
        일정 = self.일정(waiting={"2026-09-16", "2026-09-15"}, unsettled=("2026-09-10",))
        assert 일정.due_day() == "2026-09-10"

    def test_전부_대기_중이면_돌_날이_없다(self) -> None:
        일정 = self.일정(waiting={"2026-09-16", "2026-09-15", "2026-09-10"}, unsettled=("2026-09-10",))
        assert 일정.due_day() is None

    def test_대기가_아니면_오늘이_먼저다(self) -> None:
        일정 = self.일정(waiting=set(), unsettled=("2026-09-10",))
        assert 일정.due_day() == "2026-09-16"
