"""A resumed turn's reactions land on the origin message, not on its synthetic ts."""

from __future__ import annotations

from test_worker import FakeHandler, ctx, make_worker

from slack_cli_agent.core.context import AUTO_RESUME_KEY, RequestContext
from slack_cli_agent.core.ports import HandleOutcome
from slack_cli_agent.jobs.queue import SqliteJobQueue


class TestRunOnceAutoResume:
    ORIGIN = "1700000001.000100"
    SYNTHETIC_TS = "1700000001.000101"

    def synthetic(self) -> RequestContext:
        return RequestContext(
            channel="C1", user="U1", ts=self.SYNTHETIC_TS, thread_ts=self.ORIGIN, text="이어서",
            extra={AUTO_RESUME_KEY: {"n": 1, "origin_ts": self.ORIGIN, "origin_start": 1.0}},
        )

    def test_a_failed_turn_with_a_queued_resume_gets_no_failure_mark(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=False, failure="timeout", resumed=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx(self.ORIGIN))

        worker.run_once()

        assert queue.counts() == {"COMPLETED": 1}
        assert [c for c in client.calls if c[3] == "x"] == []
        assert ("remove", "C1", self.ORIGIN, "eyes") not in client.calls

    def test_a_failed_turn_without_a_resume_still_fails(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=False, failure="timeout"))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx(self.ORIGIN))

        worker.run_once()

        assert queue.counts() == {"FAILED": 1}
        assert ("add", "C1", self.ORIGIN, "x") in client.calls

    def test_a_failed_turn_whose_answer_is_up_completes_instead_of_failing(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=False, failure="timeout", answered=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx(self.ORIGIN))

        worker.run_once()

        assert queue.counts() == {"COMPLETED": 1}
        assert ("add", "C1", self.ORIGIN, "x") in client.calls
        assert queue.enqueue(ctx(self.ORIGIN), max_attempts=3) is False

    def test_the_resumed_turn_that_succeeds_marks_the_origin_done(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        queue.enqueue(self.synthetic())

        worker.run_once()

        assert ("add", "C1", self.ORIGIN, "white_check_mark") in client.calls
        assert ("add", "C1", self.SYNTHETIC_TS, "white_check_mark") not in client.calls

    def test_the_last_resumed_turn_failing_marks_the_origin_failed(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=False, failure="timeout"))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(self.synthetic())

        worker.run_once()

        assert ("add", "C1", self.ORIGIN, "x") in client.calls
        assert ("add", "C1", self.SYNTHETIC_TS, "x") not in client.calls

    def test_a_resumed_turn_that_queues_the_next_one_keeps_the_origin_open(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=False, failure="timeout", resumed=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(self.synthetic())

        worker.run_once()

        assert [c for c in client.calls if c[2] == self.ORIGIN and c[0] == "add"] == []


class TestResumeSurvivesRestart:
    ORIGIN = "1700000001.000100"

    def synthetic(self) -> RequestContext:
        return RequestContext(
            channel="C1", user="U1", ts="1700000001.000101", thread_ts=self.ORIGIN, text="이어서",
            extra={AUTO_RESUME_KEY: {"n": 1, "origin_ts": self.ORIGIN, "origin_start": 1.0}},
        )

    def test_a_queued_resume_is_claimed_by_a_new_process_with_its_step(self, database) -> None:
        SqliteJobQueue(database).enqueue(self.synthetic())

        job = SqliteJobQueue(database).claim_next("worker-after-restart")

        assert job is not None
        assert job.context.extra[AUTO_RESUME_KEY]["n"] == 1
        assert job.context.extra[AUTO_RESUME_KEY]["origin_ts"] == self.ORIGIN

    def test_a_resume_running_at_the_restart_is_requeued_with_its_step(self, database) -> None:
        now = [1000.0]
        before = SqliteJobQueue(database, now=lambda: now[0])
        before.enqueue(self.synthetic())
        assert before.claim_next("worker-before-restart") is not None
        now[0] += 5000

        result = SqliteJobQueue(database, now=lambda: now[0]).reclaim_stale(now[0] - 600, max_attempts=3)

        assert [c.extra[AUTO_RESUME_KEY]["n"] for c in result.requeued] == [1]
        again = SqliteJobQueue(database, now=lambda: now[0]).claim_next("worker-after-restart")
        assert again is not None and again.attempts == 2
