"""Admin commands run once across processes.

Admin commands bypass the jobs queue, so ingress and worker reading the same
message could both run it; some commands change result when run twice.
"""

from __future__ import annotations

import pytest

from slack_cli_agent.storage.admin_claims import AdminClaims, ClaimState


@pytest.fixture
def 점유(database):
    시각 = [100.0]
    return AdminClaims(database, now=lambda: 시각[0]), 시각


class Test먼저_집은_쪽만_실행한다:
    def test_처음_집으면_참이다(self, 점유) -> None:
        claims, _ = 점유
        assert claims.claim("C1", "1.1", owner="ingress") is True

    def test_이미_집힌_것은_거짓이다(self, 점유) -> None:
        claims, _ = 점유
        claims.claim("C1", "1.1", owner="ingress")
        assert claims.claim("C1", "1.1", owner="worker") is False

    def test_다른_메시지는_따로_집는다(self, 점유) -> None:
        claims, _ = 점유
        claims.claim("C1", "1.1", owner="ingress")
        assert claims.claim("C1", "1.2", owner="worker") is True

    def test_끝난_뒤에도_다시_안_집힌다(self, 점유) -> None:
        """If the completion record vanishes, catch-up reruns the same command."""
        claims, _ = 점유
        claims.claim("C1", "1.1", owner="ingress")
        claims.finish("C1", "1.1", owner="ingress", ok=True)
        assert claims.claim("C1", "1.1", owner="worker") is False

    def test_실패한_뒤에도_다시_안_집힌다(self, 점유) -> None:
        """Part of the command may already have run, so retrying is riskier."""
        claims, _ = 점유
        claims.claim("C1", "1.1", owner="ingress")
        claims.finish("C1", "1.1", owner="ingress", ok=False, failure="터짐")
        assert claims.claim("C1", "1.1", owner="worker") is False


class Test점유한_프로세스가_죽으면_회수한다:
    """Left as RUNNING, catch-up finds the message every time but the claim blocks it:
    nobody runs it and no marker is left."""

    def test_임계를_넘긴_것만_회수한다(self, 점유) -> None:
        claims, 시각 = 점유
        claims.claim("C1", "1.1", owner="죽은쪽")
        시각[0] = 500.0
        assert [(c.channel, c.ts) for c in claims.reclaim_stale(시각[0] - 300.0)] == [("C1", "1.1")]

    def test_아직_도는_것은_안_건드린다(self, 점유) -> None:
        claims, 시각 = 점유
        claims.claim("C1", "1.1", owner="도는쪽")
        시각[0] = 200.0
        assert claims.reclaim_stale(시각[0] - 300.0) == []

    def test_끝난_것은_회수_대상이_아니다(self, 점유) -> None:
        claims, 시각 = 점유
        claims.claim("C1", "1.1", owner="ingress")
        claims.finish("C1", "1.1", owner="ingress", ok=True)
        시각[0] = 500.0
        assert claims.reclaim_stale(시각[0] - 300.0) == []

    def test_회수한_것은_실패로_남고_다시_안_집힌다(self, 점유) -> None:
        claims, 시각 = 점유
        claims.claim("C1", "1.1", owner="죽은쪽")
        시각[0] = 500.0
        claims.reclaim_stale(시각[0] - 300.0)
        assert claims.claim("C1", "1.1", owner="worker") is False
        assert claims.state("C1", "1.1") is ClaimState.FAILED


class Test종료는_점유한_쪽만_한다:
    """If the original process overwrites with DONE unconditionally even after a
    reclaim, the reclaim has no effect: the normal run and the reclaim result race."""

    def test_점유한_쪽이_닫으면_참이다(self, 점유) -> None:
        claims, _ = 점유
        claims.claim("C1", "1.1", owner="ingress")
        assert claims.finish("C1", "1.1", owner="ingress", ok=True) is True

    def test_회수된_뒤에는_못_닫는다(self, 점유) -> None:
        claims, 시각 = 점유
        claims.claim("C1", "1.1", owner="느린쪽")
        시각[0] = 500.0
        claims.reclaim_stale(시각[0] - 300.0)
        assert claims.finish("C1", "1.1", owner="느린쪽", ok=True) is False
        assert claims.state("C1", "1.1") is ClaimState.FAILED

    def test_다른_쪽이_닫으려_해도_안_된다(self, 점유) -> None:
        claims, _ = 점유
        claims.claim("C1", "1.1", owner="ingress")
        assert claims.finish("C1", "1.1", owner="worker", ok=True) is False
        assert claims.state("C1", "1.1") is ClaimState.RUNNING


class Test오래된_기록을_지운다:
    """Pruning younger than the catch-up window reruns the command in between."""

    def test_임계보다_오래된_완료를_지운다(self, 점유) -> None:
        claims, 시각 = 점유
        claims.claim("C1", "1.1", owner="ingress")
        claims.finish("C1", "1.1", owner="ingress", ok=True)
        시각[0] = 1000.0
        assert claims.purge(시각[0] - 500.0, failures_before=시각[0] - 500.0) == 1
        assert claims.state("C1", "1.1") is None

    def test_최근_것은_안_지운다(self, 점유) -> None:
        claims, 시각 = 점유
        claims.claim("C1", "1.1", owner="ingress")
        claims.finish("C1", "1.1", owner="ingress", ok=True)
        시각[0] = 300.0
        assert claims.purge(시각[0] - 500.0, failures_before=시각[0] - 500.0) == 0

    def test_실패는_완료보다_오래_남긴다(self, 점유) -> None:
        """A failure marker (x) is a catch-up target and keeps being rediscovered.
        If this row disappears, the command reruns."""
        claims, 시각 = 점유
        claims.claim("C1", "1.1", owner="ingress")
        claims.finish("C1", "1.1", owner="ingress", ok=False, failure="터짐")
        시각[0] = 10000.0
        assert claims.purge(시각[0] - 500.0, failures_before=50.0) == 0
        assert claims.state("C1", "1.1") is ClaimState.FAILED

    def test_실패도_충분히_지나면_지운다(self, 점유) -> None:
        """Without pruning the ledger grows without bound. Past the maximum catch-up
        window the message is never picked up again, so pruning is safe."""
        claims, 시각 = 점유
        claims.claim("C1", "1.1", owner="ingress")
        claims.finish("C1", "1.1", owner="ingress", ok=False, failure="터짐")
        시각[0] = 10000.0
        assert claims.purge(시각[0] - 500.0, failures_before=시각[0] - 100.0) == 1
        assert claims.state("C1", "1.1") is None

    def test_아직_도는_것은_안_지운다(self, 점유) -> None:
        claims, 시각 = 점유
        claims.claim("C1", "1.1", owner="ingress")
        시각[0] = 10000.0
        assert claims.purge(시각[0] - 500.0, failures_before=시각[0] - 500.0) == 0
