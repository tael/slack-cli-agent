from __future__ import annotations

from slack_cli_agent.reliability.outage import OutageTracker


class Clock:
    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value


class TestRecoveryVerdict:
    def test_continuing_to_hit_is_not_recovery(self) -> None:
        tracker = OutageTracker(reachable=lambda: True, now=Clock())
        assert tracker.check() is None
        assert tracker.check() is None

    def test_while_unreachable_it_is_not_a_recovery(self) -> None:
        tracker = OutageTracker(reachable=lambda: False, now=Clock())
        assert tracker.check() is None
        assert tracker.check() is None

    def test_on_return_gives_back_the_disconnected_time(self) -> None:
        reaches = [True]
        clock = Clock()
        tracker = OutageTracker(reachable=lambda: reaches[0], now=clock)
        tracker.check()

        reaches[0] = False
        tracker.check()
        clock.value += 90.0

        reaches[0] = True
        assert tracker.check() == 90.0

    def test_round_right_after_recovery_is_not_recovery_again(self) -> None:
        reaches = [False]
        clock = Clock()
        tracker = OutageTracker(reachable=lambda: reaches[0], now=clock)
        tracker.check()
        clock.value += 10.0
        reaches[0] = True
        assert tracker.check() == 10.0
        assert tracker.check() is None

    def test_whether_it_is_reachable_now_is_reported_separately(self) -> None:
        tracker = OutageTracker(reachable=lambda: False, now=Clock())
        tracker.check()
        assert tracker.healthy is False


class TestDisconnectedTimeCalculation:
    def test_unreachable_from_the_first_round_takes_that_point_as_start(self) -> None:
        clock = Clock()
        reaches = [False]
        tracker = OutageTracker(reachable=lambda: reaches[0], now=clock)
        tracker.check()
        clock.value += 5.0
        reaches[0] = True
        assert tracker.check() == 5.0
