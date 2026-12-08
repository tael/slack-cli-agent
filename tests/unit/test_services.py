
from __future__ import annotations

import pytest

from slack_cli_agent.core.periodic import PeriodicRunner
from slack_cli_agent.core.services import ServiceGroup


def make_runner(name: str) -> PeriodicRunner:
    return PeriodicRunner(lambda: None, 3600.0, name=name)


class TestStartupAndShutdown:
    def test_launches_all_the_executors_that_were_entered(self) -> None:
        runners = [make_runner("가"), make_runner("나")]
        group = ServiceGroup(runners, name="시험")
        group.start()
        try:
            assert all(r.is_running() for r in runners)
        finally:
            group.stop()

    def test_shutting_down_stops_everything(self) -> None:
        runners = [make_runner("가"), make_runner("나")]
        group = ServiceGroup(runners, name="시험")
        group.start()
        group.stop()
        for r in runners:
            r.join(timeout=2.0)
        assert not any(r.is_running() for r in runners)

    def test_using_with_stops_on_exit(self) -> None:
        runners = [make_runner("가"), make_runner("나")]
        group = ServiceGroup(runners, name="시험")
        with group:
            assert all(r.is_running() for r in runners)
        for r in runners:
            r.join(timeout=2.0)
        assert not any(r.is_running() for r in runners)

    def test_stops_even_if_exception_in_body(self) -> None:
        """If it does not stop on an exception exit, that thread keeps calling Slack until process exit."""
        runners = [make_runner("가")]
        group = ServiceGroup(runners, name="시험")
        with pytest.raises(RuntimeError, match="본문 실패"), group:
            raise RuntimeError("본문 실패")
        runners[0].join(timeout=2.0)
        assert not runners[0].is_running()

    def test_stops_the_rest_even_if_one_fails_to_start(self) -> None:
        """If only the earlier ones stay up, their threads are never reclaimed."""

        class launch_failure(PeriodicRunner):
            def start(self) -> None:
                raise RuntimeError("기동 실패")

        normal = make_runner("정상")
        failure = launch_failure(lambda: None, 3600.0, name="실패")
        group = ServiceGroup([normal, failure], name="시험")
        with pytest.raises(RuntimeError, match="기동 실패"):
            group.start()
        normal.join(timeout=2.0)
        assert not normal.is_running()


class TestBundleContents:
    def test_tells_the_names_of_the_executors_that_were_entered(self) -> None:
        group = ServiceGroup([make_runner("가"), make_runner("나")], name="시험")
        assert group.runner_names == ("가", "나")

    def test_can_make_empty_bundle(self) -> None:
        group = ServiceGroup([], name="빈것")
        with group:
            pass
        assert group.runner_names == ()


class TestDeadRunnerSurfaced:
    """PeriodicRunner only catches Exception; any other BaseException ends just its thread while the
    process lives on."""

    def test_not_yet_started_means_all_are_seen_as_dead(self) -> None:
        group = ServiceGroup([make_runner("가")], name="시험")

        assert group.dead_runners() == ("가",)

    def test_after_launch_nothing_is_dead(self) -> None:
        group = ServiceGroup([make_runner("가"), make_runner("나")], name="시험")
        with group:
            assert group.dead_runners() == ()

    def test_tells_executor_name_whose_thread_ended(self) -> None:
        dies = PeriodicRunner(lambda: None, 3600.0, name="죽는다")
        lives = make_runner("산다")
        group = ServiceGroup([dies, lives], name="시험")
        with group:
            dies.stop()
            dies.join(timeout=2.0)

            assert group.dead_runners() == ("죽는다",)

    def test_given_a_watch_period_it_notifies_about_dead_ones(self) -> None:
        notification: list[str] = []
        dies = PeriodicRunner(lambda: None, 3600.0, name="죽는다")
        group = ServiceGroup(
            [dies], name="시험", watch_interval_sec=3600.0, notify=notification.append
        )
        with group:
            dies.stop()
            dies.join(timeout=2.0)
            group.check_alive()

        assert len(notification) == 1
        assert "죽는다" in notification[0]

    def test_same_state_does_not_notify_again(self) -> None:
        notification: list[str] = []
        dies = PeriodicRunner(lambda: None, 3600.0, name="죽는다")
        group = ServiceGroup(
            [dies], name="시험", watch_interval_sec=3600.0, notify=notification.append
        )
        with group:
            dies.stop()
            dies.join(timeout=2.0)
            group.check_alive()
            group.check_alive()

        assert len(notification) == 1

    def test_given_a_watch_period_the_watch_executor_also_comes_up(self) -> None:
        group = ServiceGroup([make_runner("가")], name="시험", watch_interval_sec=3600.0)
        with group:
            assert "시험_watch" in group.runner_names
            # A name alone cannot tell this from not having started it, so check the thread.
            assert group._watch is not None and group._watch.is_running()

    def test_without_a_watch_period_no_watch_executor_is_made(self) -> None:
        group = ServiceGroup([make_runner("가")], name="시험")
        with group:
            assert group.runner_names == ("가",)
