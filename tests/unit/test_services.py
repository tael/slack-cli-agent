
from __future__ import annotations

import pytest

from slack_cli_agent.core.periodic import PeriodicRunner
from slack_cli_agent.core.services import ServiceGroup


def make_runner(name: str) -> PeriodicRunner:
    return PeriodicRunner(lambda: None, 3600.0, name=name)


class Test기동과종료:
    def test_들어간_실행기를_전부_띄운다(self) -> None:
        runners = [make_runner("가"), make_runner("나")]
        group = ServiceGroup(runners, name="시험")
        group.start()
        try:
            assert all(r.is_running() for r in runners)
        finally:
            group.stop()

    def test_종료하면_전부_멈춘다(self) -> None:
        runners = [make_runner("가"), make_runner("나")]
        group = ServiceGroup(runners, name="시험")
        group.start()
        group.stop()
        for r in runners:
            r.join(timeout=2.0)
        assert not any(r.is_running() for r in runners)

    def test_with_로_쓰면_빠져나갈_때_멈춘다(self) -> None:
        runners = [make_runner("가"), make_runner("나")]
        group = ServiceGroup(runners, name="시험")
        with group:
            assert all(r.is_running() for r in runners)
        for r in runners:
            r.join(timeout=2.0)
        assert not any(r.is_running() for r in runners)

    def test_본문에서_예외가_나도_멈춘다(self) -> None:
        """If it does not stop on an exception exit, that thread keeps calling Slack until process exit."""
        runners = [make_runner("가")]
        group = ServiceGroup(runners, name="시험")
        with pytest.raises(RuntimeError, match="본문 실패"), group:
            raise RuntimeError("본문 실패")
        runners[0].join(timeout=2.0)
        assert not runners[0].is_running()

    def test_하나가_기동에_실패해도_나머지를_멈춘다(self) -> None:
        """If only the earlier ones stay up, their threads are never reclaimed."""

        class 기동실패(PeriodicRunner):
            def start(self) -> None:
                raise RuntimeError("기동 실패")

        정상 = make_runner("정상")
        실패 = 기동실패(lambda: None, 3600.0, name="실패")
        group = ServiceGroup([정상, 실패], name="시험")
        with pytest.raises(RuntimeError, match="기동 실패"):
            group.start()
        정상.join(timeout=2.0)
        assert not 정상.is_running()


class Test묶음내용:
    def test_들어간_실행기의_이름을_알려준다(self) -> None:
        group = ServiceGroup([make_runner("가"), make_runner("나")], name="시험")
        assert group.runner_names == ("가", "나")

    def test_빈_묶음도_만들_수_있다(self) -> None:
        group = ServiceGroup([], name="빈것")
        with group:
            pass
        assert group.runner_names == ()


class Test죽은실행기를드러낸다:
    """PeriodicRunner only catches Exception; any other BaseException ends just its thread while the
    process lives on."""

    def test_아직_안_띄웠으면_전부_죽은_것으로_본다(self) -> None:
        group = ServiceGroup([make_runner("가")], name="시험")

        assert group.dead_runners() == ("가",)

    def test_띄운_뒤에는_죽은_것이_없다(self) -> None:
        group = ServiceGroup([make_runner("가"), make_runner("나")], name="시험")
        with group:
            assert group.dead_runners() == ()

    def test_스레드가_끝난_실행기를_이름으로_알려준다(self) -> None:
        죽는다 = PeriodicRunner(lambda: None, 3600.0, name="죽는다")
        산다 = make_runner("산다")
        group = ServiceGroup([죽는다, 산다], name="시험")
        with group:
            죽는다.stop()
            죽는다.join(timeout=2.0)

            assert group.dead_runners() == ("죽는다",)

    def test_감시_주기를_주면_죽은_것을_알린다(self) -> None:
        알림: list[str] = []
        죽는다 = PeriodicRunner(lambda: None, 3600.0, name="죽는다")
        group = ServiceGroup(
            [죽는다], name="시험", watch_interval_sec=3600.0, notify=알림.append
        )
        with group:
            죽는다.stop()
            죽는다.join(timeout=2.0)
            group.check_alive()

        assert len(알림) == 1
        assert "죽는다" in 알림[0]

    def test_같은_상태면_다시_알리지_않는다(self) -> None:
        알림: list[str] = []
        죽는다 = PeriodicRunner(lambda: None, 3600.0, name="죽는다")
        group = ServiceGroup(
            [죽는다], name="시험", watch_interval_sec=3600.0, notify=알림.append
        )
        with group:
            죽는다.stop()
            죽는다.join(timeout=2.0)
            group.check_alive()
            group.check_alive()

        assert len(알림) == 1

    def test_감시_주기를_주면_감시_실행기도_함께_뜬다(self) -> None:
        group = ServiceGroup([make_runner("가")], name="시험", watch_interval_sec=3600.0)
        with group:
            assert "시험_watch" in group.runner_names
            # A name alone cannot tell this from not having started it, so check the thread.
            assert group._watch is not None and group._watch.is_running()

    def test_감시_주기가_없으면_감시_실행기를_안_만든다(self) -> None:
        group = ServiceGroup([make_runner("가")], name="시험")
        with group:
            assert group.runner_names == ("가",)
