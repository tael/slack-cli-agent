"""Admin commands run once across processes.

Admin commands bypass the jobs queue, so ingress and worker reading the same
message could both run it; some commands change result when run twice.
"""

from __future__ import annotations

import pytest

from slack_cli_agent.storage.admin_claims import AdminClaims, ClaimState


@pytest.fixture
def occupancy(database):
    clock_time = [100.0]
    return AdminClaims(database, now=lambda: clock_time[0]), clock_time


class TestOnlyFirstClaimerExecutes:
    def test_first_pick_is_true(self, occupancy) -> None:
        claims, _ = occupancy
        assert claims.claim("C1", "1.1", owner="ingress") is True

    def test_already_picked_is_false(self, occupancy) -> None:
        claims, _ = occupancy
        claims.claim("C1", "1.1", owner="ingress")
        assert claims.claim("C1", "1.1", owner="worker") is False

    def test_other_messages_are_picked_separately(self, occupancy) -> None:
        claims, _ = occupancy
        claims.claim("C1", "1.1", owner="ingress")
        assert claims.claim("C1", "1.2", owner="worker") is True

    def test_is_not_picked_up_again_even_after_finishing(self, occupancy) -> None:
        """If the completion record vanishes, catch-up reruns the same command."""
        claims, _ = occupancy
        claims.claim("C1", "1.1", owner="ingress")
        claims.finish("C1", "1.1", owner="ingress", ok=True)
        assert claims.claim("C1", "1.1", owner="worker") is False

    def test_not_picked_up_again_even_after_failure(self, occupancy) -> None:
        """Part of the command may already have run, so retrying is riskier."""
        claims, _ = occupancy
        claims.claim("C1", "1.1", owner="ingress")
        claims.finish("C1", "1.1", owner="ingress", ok=False, failure="터짐")
        assert claims.claim("C1", "1.1", owner="worker") is False


class TestClaimReclaimedWhenClaimingProcessDies:
    """Left as RUNNING, catch-up finds the message every time but the claim blocks it:
    nobody runs it and no marker is left."""

    def test_reclaims_only_those_over_threshold(self, occupancy) -> None:
        claims, clock_time = occupancy
        claims.claim("C1", "1.1", owner="죽은쪽")
        clock_time[0] = 500.0
        assert [(c.channel, c.ts) for c in claims.reclaim_stale(clock_time[0] - 300.0)] == [("C1", "1.1")]

    def test_still_running_one_is_not_touched(self, occupancy) -> None:
        claims, clock_time = occupancy
        claims.claim("C1", "1.1", owner="도는쪽")
        clock_time[0] = 200.0
        assert claims.reclaim_stale(clock_time[0] - 300.0) == []

    def test_finished_ones_are_not_reclaim_targets(self, occupancy) -> None:
        claims, clock_time = occupancy
        claims.claim("C1", "1.1", owner="ingress")
        claims.finish("C1", "1.1", owner="ingress", ok=True)
        clock_time[0] = 500.0
        assert claims.reclaim_stale(clock_time[0] - 300.0) == []

    def test_what_was_reclaimed_stays_as_a_failure_and_is_not_picked_again(self, occupancy) -> None:
        claims, clock_time = occupancy
        claims.claim("C1", "1.1", owner="죽은쪽")
        clock_time[0] = 500.0
        claims.reclaim_stale(clock_time[0] - 300.0)
        assert claims.claim("C1", "1.1", owner="worker") is False
        assert claims.state("C1", "1.1") is ClaimState.FAILED


class TestOnlyClaimerShutsDown:
    """If the original process overwrites with DONE unconditionally even after a
    reclaim, the reclaim has no effect: the normal run and the reclaim result race."""

    def test_it_is_true_when_the_occupying_side_closes(self, occupancy) -> None:
        claims, _ = occupancy
        claims.claim("C1", "1.1", owner="ingress")
        assert claims.finish("C1", "1.1", owner="ingress", ok=True) is True

    def test_cannot_close_after_reclaim(self, occupancy) -> None:
        claims, clock_time = occupancy
        claims.claim("C1", "1.1", owner="느린쪽")
        clock_time[0] = 500.0
        claims.reclaim_stale(clock_time[0] - 300.0)
        assert claims.finish("C1", "1.1", owner="느린쪽", ok=True) is False
        assert claims.state("C1", "1.1") is ClaimState.FAILED

    def test_it_cannot_be_closed_even_if_the_other_side_tries(self, occupancy) -> None:
        claims, _ = occupancy
        claims.claim("C1", "1.1", owner="ingress")
        assert claims.finish("C1", "1.1", owner="worker", ok=True) is False
        assert claims.state("C1", "1.1") is ClaimState.RUNNING


class TestOldRecordsDeleted:
    """Pruning younger than the catch-up window reruns the command in between."""

    def test_deletes_completions_older_than_threshold(self, occupancy) -> None:
        claims, clock_time = occupancy
        claims.claim("C1", "1.1", owner="ingress")
        claims.finish("C1", "1.1", owner="ingress", ok=True)
        clock_time[0] = 1000.0
        assert claims.purge(clock_time[0] - 500.0, failures_before=clock_time[0] - 500.0) == 1
        assert claims.state("C1", "1.1") is None

    def test_recent_ones_are_not_deleted(self, occupancy) -> None:
        claims, clock_time = occupancy
        claims.claim("C1", "1.1", owner="ingress")
        claims.finish("C1", "1.1", owner="ingress", ok=True)
        clock_time[0] = 300.0
        assert claims.purge(clock_time[0] - 500.0, failures_before=clock_time[0] - 500.0) == 0

    def test_failure_is_kept_longer_than_done(self, occupancy) -> None:
        """A failure marker (x) is a catch-up target and keeps being rediscovered.
        If this row disappears, the command reruns."""
        claims, clock_time = occupancy
        claims.claim("C1", "1.1", owner="ingress")
        claims.finish("C1", "1.1", owner="ingress", ok=False, failure="터짐")
        clock_time[0] = 10000.0
        assert claims.purge(clock_time[0] - 500.0, failures_before=50.0) == 0
        assert claims.state("C1", "1.1") is ClaimState.FAILED

    def test_failure_is_also_deleted_after_enough_time(self, occupancy) -> None:
        """Without pruning the ledger grows without bound. Past the maximum catch-up
        window the message is never picked up again, so pruning is safe."""
        claims, clock_time = occupancy
        claims.claim("C1", "1.1", owner="ingress")
        claims.finish("C1", "1.1", owner="ingress", ok=False, failure="터짐")
        clock_time[0] = 10000.0
        assert claims.purge(clock_time[0] - 500.0, failures_before=clock_time[0] - 100.0) == 1
        assert claims.state("C1", "1.1") is None

    def test_still_running_one_is_not_deleted(self, occupancy) -> None:
        claims, clock_time = occupancy
        claims.claim("C1", "1.1", owner="ingress")
        clock_time[0] = 10000.0
        assert claims.purge(clock_time[0] - 500.0, failures_before=clock_time[0] - 500.0) == 0
