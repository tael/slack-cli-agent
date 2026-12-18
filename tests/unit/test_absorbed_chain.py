"""Messages collapsed behind a resuming turn take the chain's final mark, not an instant x."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from test_worker import FakeHandler, ctx, make_worker

from slack_cli_agent.core.auto_resume import synthetic_ts
from slack_cli_agent.core.context import AUTO_RESUME_KEY, RequestContext, queue_absorbed_targets
from slack_cli_agent.core.ports import HandleOutcome

ORIGIN = "1700000001.000100"
BURIED = "1700000000.000050"


def step_ctx(n: int, absorbed: list[str] | None = None) -> RequestContext:
    step: dict = {"n": n, "origin_ts": ORIGIN, "origin_start": 1.0}
    if absorbed is not None:
        step["absorbed"] = absorbed
    return RequestContext(
        channel="C1", user="U1", ts=synthetic_ts(ORIGIN, n), thread_ts=ORIGIN, text="이어서",
        extra={AUTO_RESUME_KEY: step},
    )


@dataclass
class ResumingHandler(FakeHandler):
    """Queues the next resume step while handling, as the auto-resume path does."""

    queue: Any = None
    outcomes: list[HandleOutcome] = field(default_factory=list)

    def handle(self, request: RequestContext) -> HandleOutcome:
        outcome = self.outcomes.pop(0)
        if outcome.resumed:
            step = (request.extra or {}).get(AUTO_RESUME_KEY) or {}
            self.queue.enqueue(step_ctx(int(step.get("n") or 0) + 1))
        return outcome


def run_chain(database, outcomes: list[HandleOutcome]):
    handler = ResumingHandler(queue=None, outcomes=list(outcomes))
    worker, queue, client = make_worker(
        database=database, handler=handler,
    )
    handler.queue = queue
    queue.enqueue(ctx(BURIED, ORIGIN))
    queue.enqueue(ctx(ORIGIN))
    for _ in outcomes:
        worker.run_once()
    return worker, queue, client


class TestAbsorbedMessagesFollowTheChain:
    def test_a_timeout_resume_that_succeeds_marks_the_absorbed_message_done(self, database) -> None:
        _, _, client = run_chain(database, [
            HandleOutcome(ok=False, failure="timeout", resumed=True), HandleOutcome(ok=True),
        ])

        assert ("add", "C1", BURIED, "white_check_mark") in client.calls
        assert ("add", "C1", BURIED, "x") not in client.calls

    def test_the_absorbed_message_is_not_marked_while_the_chain_is_open(self, database) -> None:
        _, _, client = run_chain(database, [HandleOutcome(ok=False, failure="timeout", resumed=True)])

        assert [c for c in client.calls if c[2] == BURIED and c[0] == "add"] == []

    def test_a_chain_that_ends_failed_marks_the_absorbed_message_failed(self, database) -> None:
        _, _, client = run_chain(database, [
            HandleOutcome(ok=False, failure="timeout", resumed=True),
            HandleOutcome(ok=False, failure="boom"),
        ])

        assert ("add", "C1", BURIED, "x") in client.calls

    def test_the_list_rides_through_a_middle_step(self, database) -> None:
        _, _, client = run_chain(database, [
            HandleOutcome(ok=False, failure="timeout", resumed=True),
            HandleOutcome(ok=False, failure="timeout", resumed=True),
            HandleOutcome(ok=True),
        ])

        assert ("add", "C1", BURIED, "white_check_mark") in client.calls
        assert [c for c in client.calls if c[2] == BURIED and c[0] == "add"] == [
            ("add", "C1", BURIED, "white_check_mark")
        ]

    def test_a_crashed_chain_settles_the_absorbed_message_with_the_origin(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        queue.enqueue(step_ctx(1, absorbed=[BURIED]))
        job = queue.claim_next("w")
        queue.complete(job.id, True, "", lease=job.lease)
        client.reactions_get = lambda channel, timestamp: {"message": {"reactions": [{"name": "eyes"}]}}

        worker.settle_orphaned_resume_marks()

        assert ("add", "C1", BURIED, "white_check_mark") in client.calls
        assert ("add", "C1", ORIGIN, "white_check_mark") in client.calls

    def test_attaching_to_a_row_that_is_not_queued_reports_false(self, database) -> None:
        _, queue, _ = make_worker(database=database)

        assert queue.attach_absorbed("C1", synthetic_ts(ORIGIN, 1), [BURIED]) is False

    def test_a_next_step_buried_behind_a_new_message_passes_its_list_on(self, database) -> None:
        handler = ResumingHandler(queue=None, outcomes=[
            HandleOutcome(ok=False, failure="timeout", resumed=True), HandleOutcome(ok=True),
        ])
        worker, queue, client = make_worker(database=database, handler=handler)
        handler.queue = queue
        queue.enqueue(ctx(BURIED, ORIGIN))
        queue.enqueue(ctx(ORIGIN))
        worker.run_once()
        queue.enqueue(ctx("1700000009.000001", ORIGIN))

        worker.run_once()

        assert ("add", "C1", BURIED, "white_check_mark") in client.calls
        assert ("add", "C1", ORIGIN, "white_check_mark") in client.calls

    def test_reclaim_failing_a_step_marks_its_absorbed_messages_failed(self, database) -> None:
        from slack_cli_agent.jobs.ports import ReclaimResult

        worker, _, client = make_worker(database=database)
        worker._heartbeat.reclaim_stale = lambda live: ReclaimResult(requeued=[], failed=[step_ctx(1, [BURIED])])

        worker.reclaim()

        assert ("add", "C1", BURIED, "x") in client.calls

    def test_reclaim_failing_a_representative_marks_the_messages_buried_behind_it(self, database) -> None:
        from slack_cli_agent.jobs.ports import ReclaimResult

        worker, _, client = make_worker(database=database)
        representative = ctx(ORIGIN)
        worker._skip_groups[representative.key] = [ctx(BURIED, ORIGIN)]
        worker._heartbeat.reclaim_stale = lambda live: ReclaimResult(requeued=[], failed=[representative])

        worker.reclaim()

        assert ("add", "C1", BURIED, "x") in client.calls


class TestAbsorbedListSurvivesTheProcess:
    def test_the_claim_stores_the_buried_messages_on_the_representative_row(self, database) -> None:
        _, queue, _ = make_worker(database=database)
        queue.enqueue(ctx(BURIED, ORIGIN))
        queue.enqueue(ctx(ORIGIN))

        job, buried = queue.claim_next_representative("w")

        assert job is not None and len(buried) == 1
        assert queue_absorbed_targets(job.context) == [BURIED]

    def test_a_requeued_representative_still_carries_the_list_for_a_new_worker(self, database) -> None:
        _, queue, _ = make_worker(database=database)
        queue.enqueue(ctx(BURIED, ORIGIN))
        queue.enqueue(ctx(ORIGIN))
        job, _ = queue.claim_next_representative("w")
        queue.requeue(job.id, lease=job.lease)

        handler = FakeHandler()
        fresh, _, client = make_worker(database=database, handler=handler)
        fresh.run_once()

        assert ("add", "C1", BURIED, "white_check_mark") in client.calls

    def test_a_shutdown_requeue_does_not_lose_the_list(self, database) -> None:
        worker, queue, _ = make_worker(database=database)
        queue.enqueue(ctx(BURIED, ORIGIN))
        queue.enqueue(ctx(ORIGIN))
        job, buried = queue.claim_next_representative("w")
        worker._bury_behind(job, buried)
        worker._running[job.id] = job
        worker.shutdown()

        fresh, _, client = make_worker(database=database)
        fresh.run_once()

        assert ("add", "C1", BURIED, "white_check_mark") in client.calls

    def test_a_representative_that_absorbs_a_requeued_one_inherits_its_list(self, database) -> None:
        _, queue, _ = make_worker(database=database)
        queue.enqueue(ctx(BURIED, ORIGIN))
        queue.enqueue(ctx(ORIGIN))
        job, _ = queue.claim_next_representative("w")
        queue.requeue(job.id, lease=job.lease)
        queue.enqueue(ctx("1700000009.000001", ORIGIN))

        newer, buried = queue.claim_next_representative("w")

        assert newer is not None and len(buried) == 1
        assert set(queue_absorbed_targets(newer.context)) == {BURIED, ORIGIN}

    def test_a_failing_attach_settles_the_absorbed_message_instead_of_leaving_it_open(self, database) -> None:
        handler = ResumingHandler(queue=None, outcomes=[HandleOutcome(ok=False, failure="timeout", resumed=True)])
        worker, queue, client = make_worker(database=database, handler=handler)
        handler.queue = queue

        def broken(*args, **kwargs):
            raise RuntimeError("db")

        queue.attach_absorbed = broken
        queue.enqueue(ctx(BURIED, ORIGIN))
        queue.enqueue(ctx(ORIGIN))
        worker.run_once()

        assert ("add", "C1", BURIED, "x") in client.calls
