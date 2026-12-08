from __future__ import annotations

import contextlib

from slack_cli_agent.reliability.startup import StartupCatchup


class _Sweeper:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1


def test_첫_호출에_캐치업한다() -> None:
    sweep = _Sweeper()
    StartupCatchup(sweep).tick()
    assert sweep.calls == 1


def test_두_번_돌고_멈춘다() -> None:
    sweep = _Sweeper()
    catchup = StartupCatchup(sweep)
    for _ in range(5):
        catchup.tick()
    assert sweep.calls == 2


def test_횟수를_정할_수_있다() -> None:
    sweep = _Sweeper()
    catchup = StartupCatchup(sweep, passes=3)
    for _ in range(5):
        catchup.tick()
    assert sweep.calls == 3


def test_캐치업이_실패해도_횟수를_쓴다() -> None:
    calls = []

    def boom() -> None:
        calls.append(1)
        raise RuntimeError("조회 실패")

    catchup = StartupCatchup(boom)
    for _ in range(5):
        with contextlib.suppress(RuntimeError):
            catchup.tick()
    assert len(calls) == 2


def test_다_돌면_끝났다고_알린다() -> None:
    catchup = StartupCatchup(_Sweeper())
    assert catchup.finished is False
    catchup.tick()
    catchup.tick()
    assert catchup.finished is True
