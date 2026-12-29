
from __future__ import annotations

import threading
import time
from collections.abc import Collection
from dataclasses import dataclass, field, replace

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.jobs.heartbeat import WorkerHeartbeat
from slack_cli_agent.jobs.ports import (
    DailyCapReachedError,
    Job,
    JobFence,
    JobQueue,
    JobStatus,
    LeaseLostError,
    ReclaimResult,
)
from slack_cli_agent.jobs.queue import SqliteJobQueue
from slack_cli_agent.storage.database import Database


def ctx(ts: str, thread: str = "", channel: str = "C1") -> RequestContext:
    return RequestContext(
        channel=channel, user="U1", ts=ts, thread_ts=thread or ts, text="본문"
    )


@pytest.fixture
def queue(database) -> SqliteJobQueue:
    return SqliteJobQueue(database)


def claim(queue: SqliteJobQueue, worker: str) -> Job:
    job = queue.claim_next(worker)
    assert job is not None
    return job


def _done(queue: SqliteJobQueue, job: Job, *, ok: bool = True) -> None:
    queue.complete(job.id, ok=ok, lease=job.lease)


class TestContract:
    def test_implementation_satisfies_queue_contract(self, queue: SqliteJobQueue) -> None:
        assert isinstance(queue, JobQueue)


class TestEnqueue:
    def test_same_message_is_not_registered_twice(self, queue: SqliteJobQueue) -> None:
        assert queue.enqueue(ctx("1.1")) is True
        assert queue.enqueue(ctx("1.1")) is False

    def test_same_ts_in_different_channels_is_distinct(self, queue: SqliteJobQueue) -> None:
        assert queue.enqueue(ctx("1.1", channel="C1")) is True
        assert queue.enqueue(ctx("1.1", channel="C2")) is True

    def test_the_registered_context_is_restored_as_is(self, queue: SqliteJobQueue) -> None:
        original = ctx("1.1")
        queue.enqueue(original)
        assert queue.pending()[0].context == original


class TestEnqueueFence:
    def test_a_worker_that_lost_its_lease_cannot_enqueue(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        old = claim(queue, "w1")
        queue.reclaim_stale(deadline=time.time() + 1, max_attempts=3)
        new = claim(queue, "w2")
        assert new.lease != old.lease
        with pytest.raises(LeaseLostError):
            queue.enqueue(ctx("2.1", thread="1.1"), fence=JobFence(old.id, old.lease))
        assert [j.context.ts for j in queue.pending()] == []
        assert queue.enqueue(ctx("2.1", thread="1.1"), fence=JobFence(new.id, new.lease)) is True

    def test_a_finished_source_job_cannot_enqueue(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        job = claim(queue, "w1")
        _done(queue, job)
        with pytest.raises(LeaseLostError):
            queue.enqueue(ctx("2.1", thread="1.1"), fence=JobFence(job.id, job.lease))


class TestEnqueueDailyCap:
    def test_the_cap_counts_resume_jobs_inside_the_enqueue_transaction(self, queue: SqliteJobQueue) -> None:
        step = TestResumeChainTails.step
        assert queue.enqueue(step(1), daily_cap=1) is True
        with pytest.raises(DailyCapReachedError):
            queue.enqueue(step(2), daily_cap=1)
        assert queue.enqueue(step(2), daily_cap=2) is True

    def test_a_plain_request_that_mentions_the_key_does_not_use_the_cap(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(RequestContext(channel="C1", user="U1", ts="5.5", thread_ts="5.5", text='"auto_resume"'))
        assert queue.enqueue(TestResumeChainTails.step(1), daily_cap=1) is True

    def test_has_unfinished_sees_only_queued_or_running(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        assert queue.has_unfinished("C1", "1.1") is True
        _done(queue, claim(queue, "w"))
        assert queue.has_unfinished("C1", "1.1") is False
        assert queue.has_unfinished("C1", "9.9") is False


class TestResumeChainTails:
    @staticmethod
    def step(n: int) -> RequestContext:
        return RequestContext(
            channel="C1", user="U1", ts=f"1.{n:06d}", thread_ts="1.000000", text="이어서",
            extra={"auto_resume": {"n": n, "origin_ts": "1.000000", "origin_start": 1.0}},
        )

    def test_only_a_finished_last_step_is_a_tail(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.000000"))
        _done(queue, claim(queue, "w"))
        queue.enqueue(self.step(1))
        _done(queue, claim(queue, "w"))
        assert [(t.context.ts, t.ok) for t in queue.resume_chain_tails(0.0)] == [("1.000001", True)]
        queue.enqueue(self.step(2))
        assert queue.resume_chain_tails(0.0) == []

    def test_a_failed_tail_is_not_ok(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(self.step(1))
        _done(queue, claim(queue, "w"), ok=False)
        assert [t.ok for t in queue.resume_chain_tails(0.0)] == [False]


class TestResumeChainTailsWithAbsorbedSteps:
    @staticmethod
    def step(n: int) -> RequestContext:
        return TestResumeChainTails.step(n)

    def test_a_step_absorbed_by_a_running_representative_is_no_tail(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(self.step(1))
        queue.enqueue(ctx("5.5", "1.000000"))
        job, buried = queue.claim_next_representative("w")
        assert job is not None and len(buried) == 1
        assert queue.resume_chain_tails(0.0) == []

    def test_an_earlier_step_is_no_tail_when_the_last_one_was_absorbed(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(self.step(1))
        _done(queue, claim(queue, "w"))
        queue.enqueue(self.step(2))
        queue.enqueue(ctx("5.5", "1.000000"))
        job, _ = queue.claim_next_representative("w")
        assert job is not None
        queue.complete(job.id, True, lease=job.lease)
        assert queue.resume_chain_tails(0.0) == []


class TestClaim:
    def test_same_thread_does_not_run_concurrently(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1", "T1"))
        queue.enqueue(ctx("1.2", "T1"))

        first = queue.claim_next("w1")
        assert first is not None and first.context.ts == "1.1"
        assert queue.claim_next("w2") is None

        queue.complete(first.id, ok=True, lease=first.lease)
        second = queue.claim_next("w2")
        assert second is not None and second.context.ts == "1.2"

    def test_other_threads_run_concurrently(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1", "T1"))
        queue.enqueue(ctx("2.1", "T2"))
        assert queue.claim_next("w1") is not None
        assert queue.claim_next("w2") is not None

    def test_appears_in_registration_order(self, queue: SqliteJobQueue) -> None:
        for index in range(3):
            queue.enqueue(ctx(f"{index}.0", f"T{index}"))
            time.sleep(0.001)
        assert [claim(queue, f"w{i}").context.ts for i in range(3)] == [
            "0.0", "1.0", "2.0"
        ]

    def test_without_standby_jobs_it_is_none(self, queue: SqliteJobQueue) -> None:
        assert queue.claim_next("w1") is None

    def test_attempt_count_increases_when_picked(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        assert claim(queue, "w1").attempts == 1

    def test_thread_is_released_even_when_it_ends_in_failure(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1", "T1"))
        queue.enqueue(ctx("1.2", "T1"))
        first = claim(queue, "w1")
        queue.complete(first.id, ok=False, failure="엔진 오류", lease=first.lease)
        assert queue.claim_next("w2") is not None

    def test_comes_out_once_even_if_multiple_workers_call_simultaneously(self, database) -> None:
        SqliteJobQueue(database).enqueue(ctx("1.1"))
        claimed: list[object] = []
        barrier = threading.Barrier(4)

        def worker(name: str) -> None:
            queue = SqliteJobQueue(database)
            barrier.wait()
            job = queue.claim_next(name)
            if job is not None:
                claimed.append(job)

        threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len(claimed) == 1


class TestClaimRepresentative:
    def test_many_in_same_thread_run_only_latest_and_bury_the_rest(
        self, queue: SqliteJobQueue
    ) -> None:
        for i in range(3):
            queue.enqueue(ctx(f"1.{i}", "T1"))
            time.sleep(0.001)

        job, buried = queue.claim_next_representative("w1")

        assert job is not None and job.context.ts == "1.2"
        assert [b.ts for b in buried] == ["1.0", "1.1"]
        assert queue.counts() == {"RUNNING": 1, "COMPLETED": 2}
        assert queue.claim_next("w2") is None

    def test_a_job_with_files_is_not_buried_and_runs_after_the_representative(
        self, queue: SqliteJobQueue
    ) -> None:
        queue.enqueue(replace(ctx("1.0", "T1"), files=({"name": "memo.m4a"},)))
        queue.enqueue(ctx("1.1", "T1"))

        job, buried = queue.claim_next_representative("w1")

        assert job is not None and job.context.ts == "1.1"
        assert buried == []
        assert queue.counts() == {"RUNNING": 1, "QUEUED": 1}
        queue.complete(job.id, True, lease=job.lease)
        nxt, _ = queue.claim_next_representative("w1")
        assert nxt is not None and nxt.context.ts == "1.0"
        assert nxt.context.files

    def test_nothing_to_bury_when_there_is_only_one(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.0", "T1"))

        job, buried = queue.claim_next_representative("w1")

        assert job is not None and job.context.ts == "1.0"
        assert buried == []

    def test_without_standby_jobs_it_is_none_and_an_empty_list(self, queue: SqliteJobQueue) -> None:
        assert queue.claim_next_representative("w1") == (None, [])

    def test_another_thread_is_not_buried(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.0", "T1"))
        time.sleep(0.001)
        queue.enqueue(ctx("2.0", "T2"))

        job, buried = queue.claim_next_representative("w1")

        assert job is not None and job.context.thread_ts == "T1"
        assert buried == []
        other, _ = queue.claim_next_representative("w2")
        assert other is not None and other.context.thread_ts == "T2"

    def test_does_not_pick_up_thread_in_execution(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.0", "T1"))
        queue.enqueue(ctx("1.1", "T1"))
        running, _ = queue.claim_next_representative("w1")
        assert running is not None

        # The representative emptied the queue, so no more work is left on this thread.
        assert queue.claim_next_representative("w2") == (None, [])

    def test_a_buried_job_gets_its_context_restored_as_is(self, queue: SqliteJobQueue) -> None:
        old = ctx("1.0", "T1")
        queue.enqueue(old)
        time.sleep(0.001)
        queue.enqueue(ctx("1.1", "T1"))

        _job, buried = queue.claim_next_representative("w1")

        assert buried == [old]


class TestBlockedOnThread:
    """`claim_next` serializes per thread_ts, so this job cannot start right away if
    the thread has any other unfinished job."""

    def test_not_blocked_when_alone(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1", "T1"))
        assert queue.blocked_on_thread("T1", "1.1") is False

    def test_standby_job_in_same_thread_blocks(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1", "T1"))
        queue.enqueue(ctx("1.2", "T1"))
        assert queue.blocked_on_thread("T1", "1.2") is True

    def test_running_job_in_same_thread_blocks(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1", "T1"))
        queue.claim_next("w1")
        queue.enqueue(ctx("1.2", "T1"))
        assert queue.blocked_on_thread("T1", "1.2") is True

    def test_a_job_of_another_thread_does_not_block(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1", "T1"))
        queue.enqueue(ctx("2.1", "T2"))
        assert queue.blocked_on_thread("T2", "2.1") is False

    def test_a_finished_job_does_not_block(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1", "T1"))
        first = queue.claim_next("w1")
        assert first is not None
        queue.complete(first.id, ok=True, lease=first.lease)
        queue.enqueue(ctx("1.2", "T1"))
        assert queue.blocked_on_thread("T1", "1.2") is False


class TestPersistence:
    def test_standby_job_remains_after_restart(self, database) -> None:
        SqliteJobQueue(database).enqueue(ctx("1.1"))
        # Reopening the same DB file stands in for a process restart.
        assert [j.context.ts for j in SqliteJobQueue(database).pending()] == ["1.1"]

    def test_comes_out_again_when_reverted_during_execution(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        job = claim(queue, "w1")
        queue.requeue(job.id, lease=job.lease)
        assert queue.claim_next("w2") is not None

    def test_done_job_does_not_come_out_again(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        _done(queue, claim(queue, "w1"))
        assert queue.claim_next("w2") is None
        assert queue.counts() == {JobStatus.COMPLETED.value: 1}

    def test_deletes_jobs_that_finished_long_ago(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        _done(queue, claim(queue, "w1"))
        assert queue.purge_finished(before=time.time() + 1) == 1
        assert queue.counts() == {}


class TestReclaim:
    def test_job_whose_update_stalled_returns_to_standby(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        queue.claim_next("죽은워커")

        result = queue.reclaim_stale(deadline=time.time() + 1, max_attempts=3)

        assert [c.ts for c in result.requeued] == ["1.1"]
        assert queue.claim_next("산워커") is not None

    def test_leaves_as_failure_when_retry_upper_bound_exceeded(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        queue.claim_next("죽은워커")

        result = queue.reclaim_stale(deadline=time.time() + 1, max_attempts=1)

        assert [c.ts for c in result.failed] == ["1.1"]
        assert queue.claim_next("산워커") is None

    def test_updated_job_is_not_treated_as_stalled(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        job = claim(queue, "w1")
        queue.heartbeat(job.id, job.lease)
        assert queue.reclaim_stale(deadline=time.time() - 1, max_attempts=3).total == 0

    def test_job_held_by_caller_is_untouched_even_if_heartbeat_stale(
        self, queue: SqliteJobQueue
    ) -> None:
        """A heartbeat right after wake-up is genuinely stale; reclaiming it would attach a
        second engine to a request that is still writing its answer."""
        queue.enqueue(ctx("1.1"))
        job = claim(queue, "w1")

        result = queue.reclaim_stale(
            deadline=time.time() + 1, max_attempts=3, exclude_ids=[job.id]
        )

        assert result.total == 0
        # Still RUNNING, so the next claim on the same thread stays closed.
        assert queue.claim_next("w2") is None

    def test_returns_unheld_job_as_is(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        queue.enqueue(ctx("2.1"))
        held_job = claim(queue, "w1")
        remaining_job = claim(queue, "w1")

        result = queue.reclaim_stale(
            deadline=time.time() + 1, max_attempts=3, exclude_ids=[held_job.id]
        )

        assert [c.ts for c in result.requeued] == [remaining_job.context.ts]


class TestOwnershipVerification:
    """A reclaimed job gets a new attempt on the next claim. If the old worker returns
    meanwhile and writes a result, it overwrites the live attempt's state."""

    def test_old_worker_completion_after_reclaim_has_no_effect(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        old_attempt = claim(queue, "죽은워커")
        queue.reclaim_stale(deadline=time.time() + 1, max_attempts=3)
        new_attempt = claim(queue, "산워커")

        queue.complete(old_attempt.id, True, "", lease=old_attempt.lease)

        # A job that already finished is excluded from reclaim, so it has to be still running.
        assert queue.reclaim_stale(deadline=time.time() + 1, max_attempts=9).total == 1
        assert new_attempt.attempts != old_attempt.attempts

    def test_completing_the_currently_running_attempt_takes_effect(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        job = claim(queue, "w1")

        queue.complete(job.id, True, "", lease=job.lease)

        assert queue.reclaim_stale(deadline=time.time() + 1, max_attempts=9).total == 0

    def test_old_worker_heartbeat_after_reclaim_cannot_delay_the_stall_verdict(
        self, database: Database
    ) -> None:
        """Holds the clock directly. If an old heartbeat counts, the judgment time slips by that much."""
        clock_time = [1000.0]
        queue = SqliteJobQueue(database, now=lambda: clock_time[0])
        queue.enqueue(ctx("1.1"))
        old_attempt = claim(queue, "죽은워커")
        clock_time[0] = 1100.0
        queue.reclaim_stale(deadline=1050.0, max_attempts=9)
        claim(queue, "산워커")

        clock_time[0] = 1200.0
        queue.heartbeat(old_attempt.id, lease=old_attempt.lease)

        assert queue.reclaim_stale(deadline=1150.0, max_attempts=9).total == 1


    def test_old_worker_undo_after_reclaim_has_no_effect(self, queue: SqliteJobQueue) -> None:
        """If an old worker that is shutting down returns the live attempt to waiting,
        another worker picks up the same request twice."""
        queue.enqueue(ctx("1.1"))
        old_attempt = claim(queue, "죽은워커")
        queue.reclaim_stale(deadline=time.time() + 1, max_attempts=9)
        claim(queue, "산워커")

        queue.requeue(old_attempt.id, lease=old_attempt.lease)

        assert queue.claim_next("또다른워커") is None

    def test_reverting_the_currently_running_attempt_takes_effect(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        job = claim(queue, "w1")

        queue.requeue(job.id, lease=job.lease)

        assert queue.claim_next("w2") is not None

    def test_done_that_did_not_take_returns_false(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        old_attempt = claim(queue, "죽은워커")
        queue.reclaim_stale(deadline=time.time() + 1, max_attempts=9)
        new_attempt = claim(queue, "산워커")

        assert queue.complete(old_attempt.id, True, "", lease=old_attempt.lease) is False
        assert queue.complete(new_attempt.id, True, "", lease=new_attempt.lease) is True


    def test_old_results_are_not_applied_even_if_the_id_is_reused_after_emptying_the_rows(
        self, queue: SqliteJobQueue
    ) -> None:
        """jobs.id is a rowid and is reused after deletion. Attempt numbers also restart at
        0, so (id, attempt) alone would treat a different job as the same one."""
        queue.enqueue(ctx("1.1"))
        old_job = claim(queue, "오래된워커")
        queue.complete(old_job.id, True, "", lease=old_job.lease)
        queue.purge_finished(before=time.time() + 1)

        queue.enqueue(ctx("2.2"))
        new_job = claim(queue, "지금워커")
        assert new_job.id == old_job.id, "이 시험은 id 재사용을 전제로 한다"

        assert queue.complete(old_job.id, True, "", lease=old_job.lease) is False
        assert queue.complete(new_job.id, True, "", lease=new_job.lease) is True


@dataclass
class FakeQueue:

    calls: list[tuple[float, int]] = field(default_factory=list)
    excluded: list[tuple[int, ...]] = field(default_factory=list)
    result: ReclaimResult = field(
        default_factory=lambda: ReclaimResult(requeued=[], failed=[])
    )

    def reclaim_stale(
        self, deadline: float, max_attempts: int, exclude_ids: Collection[int] = ()
    ) -> ReclaimResult:
        self.calls.append((deadline, max_attempts))
        self.excluded.append(tuple(exclude_ids))
        return self.result


class TestWorkerHeartbeat:
    def test_the_stall_baseline_is_computed_from_the_config_value(self) -> None:
        fake = FakeQueue()
        settings = RuntimeSettings(heartbeat_stale_sec=15, job_max_attempts=3)

        WorkerHeartbeat(fake, settings, now=lambda: 1000.0).reclaim_stale()

        assert fake.calls == [(985.0, 3)]

    def test_passes_the_context_of_the_reverted_job_as_is(self) -> None:
        target = ctx("1.1")
        fake = FakeQueue(result=ReclaimResult(requeued=[target], failed=[]))

        result = WorkerHeartbeat(fake, RuntimeSettings()).reclaim_stale()

        assert result.requeued == [target]

    def test_passes_held_job_list_to_queue_as_is(self) -> None:
        fake = FakeQueue()

        WorkerHeartbeat(fake, RuntimeSettings()).reclaim_stale([7, 9])

        assert fake.excluded == [(7, 9)]


class TestFailedItemReregistration:
    """Can a failed entry be registered again?

    Because of `UNIQUE(channel, message_ts)` and `INSERT OR IGNORE`, a failed row keeps
    holding the key. Even if catch-up finds an unanswered mention, re-registration is
    silently ignored and the request is never handled.

    Completed entries are the opposite: re-registering would send the same answer
    twice, so that block stays.
    """

    def test_failed_item_is_registered_again(self, database) -> None:
        queue = SqliteJobQueue(database)
        assert queue.enqueue(ctx("1.0")) is True
        job = queue.claim_next("w")
        assert job is not None
        queue.complete(job.id, ok=False, failure="엔진 오류", lease=job.lease)

        assert queue.enqueue(ctx("1.0")) is True
        assert [j.context.ts for j in queue.pending()] == ["1.0"]

    def test_failure_record_is_erased_even_on_reregistration(self, database) -> None:
        """A leftover failure reason from an earlier round misleads the current state."""
        queue = SqliteJobQueue(database)
        queue.enqueue(ctx("1.0"))
        job = queue.claim_next("w")
        assert job is not None
        queue.complete(job.id, ok=False, failure="엔진 오류", lease=job.lease)
        queue.enqueue(ctx("1.0"))
        assert queue.counts().get(JobStatus.FAILED.value, 0) == 0

    def test_done_item_is_not_registered_again(self, database) -> None:
        queue = SqliteJobQueue(database)
        queue.enqueue(ctx("1.0"))
        job = queue.claim_next("w")
        assert job is not None
        queue.complete(job.id, ok=True, lease=job.lease)

        assert queue.enqueue(ctx("1.0")) is False
        assert queue.pending() == []

    def test_item_past_attempt_limit_is_not_registered_again(self, database) -> None:
        """If the same request keeps failing and catch-up revives it every time, it never ends."""
        queue = SqliteJobQueue(database)
        queue.enqueue(ctx("1.0"))
        for _ in range(3):
            job = queue.claim_next("w")
            assert job is not None
            queue.complete(job.id, ok=False, failure="엔진 오류", lease=job.lease)
            queue.enqueue(ctx("1.0"), max_attempts=3)
        assert queue.enqueue(ctx("1.0"), max_attempts=3) is False

    def test_the_same_item_on_standby_is_simply_ignored(self, database) -> None:
        queue = SqliteJobQueue(database)
        assert queue.enqueue(ctx("1.0")) is True
        assert queue.enqueue(ctx("1.0")) is False
        assert len(queue.pending()) == 1

    def test_same_item_in_execution_is_ignored_as_is(self, database) -> None:
        """Returning an in-progress entry to waiting would send the same answer twice."""
        queue = SqliteJobQueue(database)
        queue.enqueue(ctx("1.0"))
        queue.claim_next("w")
        assert queue.enqueue(ctx("1.0")) is False
        assert queue.pending() == []


class TestUserStop:
    def test_marks_only_the_running_job_of_the_thread(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        job = claim(queue, "w")

        assert queue.running_requester("C1", "1.1") == "U1"
        assert queue.request_stop("C1", "1.1", "U1") is True
        assert queue.stop_requested(job.id, job.lease) is True

    def test_a_repeat_for_the_same_claim_marks_nothing(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        claim(queue, "w")

        assert queue.request_stop("C1", "1.1", "U1") is True
        assert queue.request_stop("C1", "1.1", "U1") is False

    def test_a_queued_job_is_not_marked(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))

        assert queue.running_requester("C1", "1.1") is None
        assert queue.request_stop("C1", "1.1", "U1") is False

    def test_a_finished_job_is_not_marked(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        job = claim(queue, "w")
        _done(queue, job)

        assert queue.request_stop("C1", "1.1", "U1") is False
        assert queue.stop_requested(job.id, job.lease) is False

    def test_another_requester_does_not_match(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        job = claim(queue, "w")

        assert queue.request_stop("C1", "1.1", "U2") is False
        assert queue.stop_requested(job.id, job.lease) is False

    def test_another_thread_is_untouched(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        queue.enqueue(ctx("2.1"))
        first = claim(queue, "w")
        second = claim(queue, "w")

        assert queue.request_stop("C1", "1.1", "U1") is True
        assert queue.stop_requested(first.id, first.lease) is True
        assert queue.stop_requested(second.id, second.lease) is False

    def test_the_mark_does_not_survive_a_requeue_and_reclaim(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        first = claim(queue, "w")
        queue.request_stop("C1", "1.1", "U1")
        queue.requeue(first.id, lease=first.lease)

        second = claim(queue, "w")

        assert second.lease != first.lease
        assert queue.stop_requested(second.id, second.lease) is False
        assert queue.stop_requested(first.id, first.lease) is False

    def test_an_empty_lease_never_reads_as_stopped(self, queue: SqliteJobQueue) -> None:
        queue.enqueue(ctx("1.1"))
        job = claim(queue, "w")

        assert queue.stop_requested(job.id, "") is False
