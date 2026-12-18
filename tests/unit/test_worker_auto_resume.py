"""A resumed turn's reactions land on the origin message, not on its synthetic ts."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from test_worker import FakeCatchup, FakeHandler, FakeReclaimQueue, FakeSlackClient, ctx, make_worker

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.context import AUTO_RESUME_KEY, RequestContext
from slack_cli_agent.core.ports import HandleOutcome
from slack_cli_agent.core.worker import ORPHAN_MARK_MAX_ATTEMPTS, Worker
from slack_cli_agent.jobs.claim import current_fence
from slack_cli_agent.jobs.heartbeat import WorkerHeartbeat
from slack_cli_agent.jobs.ports import JobFence, ReclaimResult
from slack_cli_agent.jobs.queue import SqliteJobQueue
from slack_cli_agent.reliability.catchup import CatchupReport
from slack_cli_agent.slack.reactions import ReactionMarker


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

    def test_an_answered_turn_with_a_queued_resume_keeps_the_origin_open(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True, resumed=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx(self.ORIGIN))

        worker.run_once()

        assert queue.counts() == {"COMPLETED": 1}
        added = [c[3] for c in client.calls if c[2] == self.ORIGIN and c[0] == "add"]
        assert added == ["eyes"]

    def test_a_message_buried_behind_an_answered_resuming_turn_is_done(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True, resumed=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        representative = ctx(self.ORIGIN)
        worker._skip_groups[representative.key] = [ctx("1700000000.000050", self.ORIGIN)]
        queue.enqueue(representative)

        worker.run_once()

        assert ("add", "C1", "1700000000.000050", "white_check_mark") in client.calls

    def test_a_watching_turn_keeps_its_watch_mark_even_with_a_resume(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True, resumed=True, watching=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx(self.ORIGIN))

        worker.run_once()

        assert ("add", "C1", self.ORIGIN, "mag") in client.calls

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

        assert [c for c in client.calls if c[2] == self.ORIGIN and c[0] == "add" and c[3] != "eyes"] == []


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


class TestSyntheticJobMarksLandOnOrigin:
    ORIGIN = "1700000001.000100"
    SYNTHETIC_TS = "1700000001.000101"

    def synthetic(self) -> RequestContext:
        return RequestContext(
            channel="C1", user="U1", ts=self.SYNTHETIC_TS, thread_ts=self.ORIGIN, text="이어서",
            extra={AUTO_RESUME_KEY: {"n": 1, "origin_ts": self.ORIGIN, "origin_start": 1.0}},
        )

    @staticmethod
    def on_synthetic(client, ts: str) -> list[tuple[str, str, str, str]]:
        return [c for c in client.calls if c[2] == ts]

    def test_starting_the_resumed_turn_marks_the_origin_in_progress(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        queue.enqueue(self.synthetic())

        worker.run_once()

        assert ("add", "C1", self.ORIGIN, "eyes") in client.calls
        assert self.on_synthetic(client, self.SYNTHETIC_TS) == []

    def test_a_resume_buried_behind_a_person_s_message_settles_the_origin(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        later = ctx("1700000009.000100", self.ORIGIN)
        worker._skip_groups[later.key] = [self.synthetic()]
        queue.enqueue(later)

        worker.run_once()

        assert ("add", "C1", self.ORIGIN, "white_check_mark") in client.calls
        assert self.on_synthetic(client, self.SYNTHETIC_TS) == []

    def test_reclaim_failing_a_resume_marks_the_origin_failed(self, database) -> None:
        fake_queue = FakeReclaimQueue(result=ReclaimResult(requeued=[self.synthetic()], failed=[self.synthetic()]))
        client = FakeSlackClient()
        settings = RuntimeSettings()
        worker = Worker(
            queue=SqliteJobQueue(database), handler=FakeHandler(),
            heartbeat=WorkerHeartbeat(fake_queue, settings),
            catchup=FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[])),
            markers=ReactionMarker(client), settings=settings,
        )

        worker.reclaim()

        assert ("add", "C1", self.ORIGIN, "hourglass") in client.calls
        assert ("add", "C1", self.ORIGIN, "x") in client.calls
        assert self.on_synthetic(client, self.SYNTHETIC_TS) == []

    def test_shutdown_requeueing_a_resume_returns_the_origin_to_waiting(self, database) -> None:
        release = threading.Event()
        entered = threading.Event()

        @dataclass
        class SlowHandler:
            def handle(self, ctx: RequestContext) -> HandleOutcome:
                entered.set()
                release.wait(timeout=5)
                return HandleOutcome(ok=True)

        worker, queue, client = make_worker(database=database, handler=SlowHandler())
        queue.enqueue(self.synthetic())
        thread = threading.Thread(target=worker.run_once)
        thread.start()
        assert entered.wait(timeout=2)

        worker.shutdown()

        assert queue.counts() == {"QUEUED": 1}
        assert ("remove", "C1", self.ORIGIN, "eyes") in client.calls
        assert ("add", "C1", self.ORIGIN, "hourglass") in client.calls
        assert self.on_synthetic(client, self.SYNTHETIC_TS) == []
        release.set()
        thread.join(timeout=2)


class TestHandlerRunsUnderItsClaim:
    def test_the_handler_sees_the_claim_it_was_given(self, database) -> None:
        seen: list[JobFence | None] = []

        class Spy:
            def handle(self, ctx: RequestContext) -> HandleOutcome:
                seen.append(current_fence())
                return HandleOutcome(ok=True)

        worker, queue, _ = make_worker(database=database, handler=Spy())
        queue.enqueue(ctx("1700000001.000100"))

        worker.run_once()

        assert len(seen) == 1 and seen[0] is not None and seen[0].lease
        assert current_fence() is None


class TestSettleOrphanedResumeMarks:
    ORIGIN = "1700000001.000100"

    @staticmethod
    def reactions(client, names: list[str]) -> None:
        client.reactions_get = lambda channel, timestamp: {"message": {"reactions": [{"name": n} for n in names]}}

    def resume(self, n: int) -> RequestContext:
        from slack_cli_agent.core.auto_resume import synthetic_ts

        return RequestContext(
            channel="C1", user="U1", ts=synthetic_ts(self.ORIGIN, n), thread_ts=self.ORIGIN, text="이어서",
            extra={AUTO_RESUME_KEY: {"n": n, "origin_ts": self.ORIGIN, "origin_start": 1.0}},
        )

    def finish_tail(self, queue, *, ok: bool = True, failure: str = "") -> None:
        queue.enqueue(self.resume(1))
        job = queue.claim_next("w")
        assert job is not None
        queue.complete(job.id, ok, failure, lease=job.lease)

    def test_a_finished_chain_tail_that_left_eyes_on_the_origin_is_settled_done(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        self.finish_tail(queue)
        self.reactions(client, ["eyes"])

        worker.settle_orphaned_resume_marks()

        assert ("add", "C1", self.ORIGIN, "white_check_mark") in client.calls
        assert ("remove", "C1", self.ORIGIN, "eyes") in client.calls

    def test_a_failed_tail_settles_the_origin_failed(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        self.finish_tail(queue, ok=False, failure="boom")
        self.reactions(client, ["eyes"])

        worker.settle_orphaned_resume_marks()

        assert ("add", "C1", self.ORIGIN, "x") in client.calls

    def test_an_origin_that_already_has_its_final_mark_is_left_alone(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        self.finish_tail(queue)
        self.reactions(client, ["white_check_mark"])

        worker.settle_orphaned_resume_marks()

        assert client.calls == []

    def test_a_chain_with_a_later_step_still_queued_is_left_alone(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        self.finish_tail(queue)
        queue.enqueue(self.resume(2))
        self.reactions(client, ["eyes"])

        worker.settle_orphaned_resume_marks()

        assert client.calls == []

    def test_an_unrelated_queued_job_on_the_thread_does_not_keep_the_origin_on_eyes(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        self.finish_tail(queue)
        queue.enqueue(RequestContext(channel="C1", user="U1", ts="9.9", thread_ts=self.ORIGIN, text="x"))
        self.reactions(client, ["eyes"])

        worker.settle_orphaned_resume_marks()

        assert ("add", "C1", self.ORIGIN, "white_check_mark") in client.calls

    def test_an_origin_with_its_own_unfinished_job_is_left_alone(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        self.finish_tail(queue)
        queue.enqueue(RequestContext(channel="C1", user="U1", ts=self.ORIGIN, thread_ts=self.ORIGIN, text="x"))
        self.reactions(client, ["eyes"])

        worker.settle_orphaned_resume_marks()

        assert client.calls == []

    def test_an_origin_whose_open_job_finished_later_is_settled_on_the_next_reclaim(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        self.finish_tail(queue)
        queue.enqueue(RequestContext(channel="C1", user="U1", ts=self.ORIGIN, thread_ts=self.ORIGIN, text="x"))
        self.reactions(client, ["eyes"])
        worker.reclaim()
        assert client.calls == []
        job = queue.claim_next("w")
        assert job is not None
        queue.complete(job.id, True, lease=job.lease)

        worker.reclaim()

        assert ("add", "C1", self.ORIGIN, "white_check_mark") in client.calls

    def test_an_unreadable_origin_is_looked_up_again_on_the_next_reclaim(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        self.finish_tail(queue)
        answers = iter([RuntimeError("slack"), {"message": {"reactions": [{"name": "eyes"}]}}])

        def flaky(channel, timestamp):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

        client.reactions_get = flaky
        worker.reclaim()
        worker.reclaim()

        assert ("add", "C1", self.ORIGIN, "white_check_mark") in client.calls

    def test_an_origin_that_stays_unreadable_stops_being_looked_up(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        self.finish_tail(queue)
        lookups: list[str] = []

        def broken(channel, timestamp):
            lookups.append(timestamp)
            raise RuntimeError("message_not_found")

        client.reactions_get = broken
        for _ in range(10):
            worker.reclaim()

        assert len(lookups) == ORPHAN_MARK_MAX_ATTEMPTS

    def test_a_failure_to_read_the_chains_does_not_break_reclaim(self, database) -> None:
        worker, queue, _ = make_worker(database=database)

        def broken(since: float) -> list:
            raise RuntimeError("db")

        queue.resume_chain_tails = broken
        worker.reclaim()

    def test_only_the_first_reclaim_looks_for_orphans(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        self.finish_tail(queue)
        self.reactions(client, ["eyes"])
        worker.reclaim()
        calls = len(client.calls)
        worker.reclaim()
        assert len(client.calls) == calls

    def test_a_plain_message_that_mentions_the_key_is_not_a_chain(self, database) -> None:
        worker, queue, client = make_worker(database=database)
        queue.enqueue(RequestContext(channel="C1", user="U1", ts="1.1", thread_ts="1.1", text='"auto_resume"'))
        job = queue.claim_next("w")
        queue.complete(job.id, True, "", lease=job.lease)
        self.reactions(client, ["eyes"])
        worker.reclaim()
        assert client.calls == []
