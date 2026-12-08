from __future__ import annotations

import contextlib

from slack_cli_agent.reliability.startup import StartupCatchup


class _Sweeper:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1


def test_catches_up_on_first_call() -> None:
    sweep = _Sweeper()
    StartupCatchup(sweep).tick()
    assert sweep.calls == 1


def test_runs_twice_and_stops() -> None:
    sweep = _Sweeper()
    catchup = StartupCatchup(sweep)
    for _ in range(5):
        catchup.tick()
    assert sweep.calls == 2


def test_count_can_be_set() -> None:
    sweep = _Sweeper()
    catchup = StartupCatchup(sweep, passes=3)
    for _ in range(5):
        catchup.tick()
    assert sweep.calls == 3


def test_writes_count_even_if_catchup_fails() -> None:
    calls = []

    def boom() -> None:
        calls.append(1)
        raise RuntimeError("조회 실패")

    catchup = StartupCatchup(boom)
    for _ in range(5):
        with contextlib.suppress(RuntimeError):
            catchup.tick()
    assert len(calls) == 2


def test_announces_completion_after_going_through_all() -> None:
    catchup = StartupCatchup(_Sweeper())
    assert catchup.finished is False
    catchup.tick()
    catchup.tick()
    assert catchup.finished is True
