"""Queue-consuming worker: queue state transitions, reaction marks, catch-up dedup."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from test_admin_admission import admin_context

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.ports import HandleOutcome
from slack_cli_agent.core.worker import STOP_POLL_SEC
from slack_cli_agent.guard.watch import WATCH_MARK_EMOJI
from slack_cli_agent.jobs.heartbeat import WorkerHeartbeat
from slack_cli_agent.jobs.ports import ReclaimResult
from slack_cli_agent.jobs.queue import SqliteJobQueue
from slack_cli_agent.reliability.catchup import CatchupReport, RetryStatus
from slack_cli_agent.slack.reactions import SILENT_MARK_EMOJI, ReactionMarker


def ctx(ts: str, thread: str = "", channel: str = "C1") -> RequestContext:
    return RequestContext(channel=channel, user="U1", ts=ts, thread_ts=thread or ts, text="본문")


@dataclass
class FakeHandler:
    """Stub handler recording the contexts it got and returning a preset outcome."""

    outcome: HandleOutcome = field(default_factory=lambda: HandleOutcome(ok=True))
    received: list[RequestContext] = field(default_factory=list)

    def handle(self, ctx: RequestContext) -> HandleOutcome:
        self.received.append(ctx)
        return self.outcome


class RaisingHandler:
    """Stub handler that raises, to check the worker swallows it and fails the job."""

    def handle(self, ctx: RequestContext) -> HandleOutcome:
        raise RuntimeError("처리기 내부 오류")


@dataclass
class BlockingHandler:
    """Stub handler that blocks until release() is called."""

    release_event: threading.Event = field(default_factory=threading.Event)
    entered_event: threading.Event = field(default_factory=threading.Event)

    def handle(self, ctx: RequestContext) -> HandleOutcome:
        self.entered_event.set()
        self.release_event.wait(timeout=5)
        return HandleOutcome(ok=True)

    def release(self) -> None:
        self.release_event.set()


@dataclass
class FakeCatchup:
    """CatchupService stub recording sweep arguments and returning preset results."""

    report: CatchupReport
    calls: list[tuple[list[str], float]] = field(default_factory=list)

    retry_statuses: list[RetryStatus] = field(default_factory=list)
    retry_calls: int = 0

    def sweep(self, channels: list[str], window: float) -> CatchupReport:
        self.calls.append((channels, window))
        return self.report

    def retry_pending(self) -> list[RetryStatus]:
        self.retry_calls += 1
        return self.retry_statuses


class FakeSlackClient:
    """Slack reaction API stub recording calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, str]] = []

    def reactions_add(self, channel: str, timestamp: str, name: str) -> None:
        self.calls.append(("add", channel, timestamp, name))

    def reactions_remove(self, channel: str, timestamp: str, name: str) -> None:
        self.calls.append(("remove", channel, timestamp, name))


@dataclass
class FakeReclaimQueue:
    """Stub recording reclaim_stale calls."""

    result: ReclaimResult
    excluded: list[tuple[int, ...]] = field(default_factory=list)

    def reclaim_stale(
        self, deadline: float, max_attempts: int, exclude_ids: Collection[int] = ()
    ) -> ReclaimResult:
        self.excluded.append(tuple(exclude_ids))
        return self.result


def make_worker(
    *,
    database,
    handler=None,
    catchup=None,
    settings: RuntimeSettings | None = None,
    sleep=None,
    now=time.time,
    heartbeat_queue=None,
    admin=None,
    active=None,
    slots=None,
):
    from slack_cli_agent.core.worker import Worker

    # Idle waits are skipped, but the heartbeat thread must not become a hot write loop.
    paced_beat = sleep is None
    sleep = sleep or (lambda _seconds: None)
    settings = settings or RuntimeSettings(heartbeat_interval_sec=0.01)
    queue = SqliteJobQueue(database, now=now)
    client = FakeSlackClient()
    markers = ReactionMarker(client)
    heartbeat = WorkerHeartbeat(heartbeat_queue or queue, settings, now=now)
    worker = Worker(
        queue=queue,
        handler=handler or FakeHandler(),
        heartbeat=heartbeat,
        catchup=catchup or FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[])),
        markers=markers,
        settings=settings,
        now=now,
        sleep=sleep,
        admin=admin,
        active=active,
        slots=slots,
    )
    if paced_beat:
        worker._heartbeat_wait = threading.Event.wait
    return worker, queue, client


class TestRunOnceEmpty:
    def test_empty_queue_returns_false_and_does_not_call_handler(self, database) -> None:
        handler = FakeHandler()
        worker, _queue, _client = make_worker(database=database, handler=handler)

        assert worker.run_once() is False
        assert handler.received == []


class TestActiveRegistry:
    def test_held_in_registry_while_processing_and_removed_when_done(self, database) -> None:
        from slack_cli_agent.core.lifecycle import InflightRegistry

        registry = InflightRegistry()
        seen: list[dict] = []

        @dataclass
        class SnapshotHandler:
            def handle(self, context: RequestContext) -> HandleOutcome:
                seen.extend(registry.snapshot(now=1000.0))
                return HandleOutcome(ok=True)

        worker, queue, _client = make_worker(
            database=database, handler=SnapshotHandler(), now=lambda: 1000.0, active=registry
        )
        queue.enqueue(ctx("1.1", channel="C9"))

        worker.run_once()

        assert seen == [{"channel": "C9", "ts": "1.1", "elapsed_sec": 0.0}]
        assert registry.snapshot(now=1000.0) == []


class TestRunOnceSuccess:
    def test_picking_job_passes_context_to_handler_and_success_done_is_invoked(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True))
        worker, queue, _client = make_worker(database=database, handler=handler, now=lambda: 1000.0)
        original = ctx("1.1")
        queue.enqueue(original)

        assert worker.run_once() is True

        assert handler.received == [original.with_first_reaction(1000.0).with_claim(1000.0, 1000.0)]
        assert queue.counts() == {"COMPLETED": 1}

    def test_starting_processing_stamps_first_reaction_clock_time_in_context(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True))
        worker, queue, _client = make_worker(database=database, handler=handler, now=lambda: 1000.0)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert len(handler.received) == 1
        assert handler.received[0].first_reaction_at == 1000.0

    def test_first_reaction_time_already_stamped_is_not_pushed_back_on_reprocessing(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True))
        worker, queue, _client = make_worker(database=database, handler=handler, now=lambda: 2000.0)
        queue.enqueue(ctx("1.1").with_first_reaction(1500.0))

        worker.run_once()

        assert handler.received[0].first_reaction_at == 1500.0

    def test_success_leaves_processed_and_done_markers(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert ("add", "C1", "1.1", "eyes") in client.calls
        assert ("add", "C1", "1.1", "white_check_mark") in client.calls

    def test_clears_standby_marker_when_job_picked(self, database) -> None:
        """A leftover hourglass from ingress makes a running job look like it is still waiting."""
        worker, queue, client = make_worker(database=database)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert ("remove", "C1", "1.1", "hourglass") in client.calls


class TestRunOnceFailure:
    def test_failure_calls_done_with_false_and_reason_and_leaves_x_marker(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=False, failure="엔진 오류"))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert queue.counts() == {"FAILED": 1}
        assert ("add", "C1", "1.1", "x") in client.calls


class TestRunOnceException:
    def test_worker_survives_handler_exception_and_job_is_done_as_failure(self, database) -> None:
        worker, queue, client = make_worker(database=database, handler=RaisingHandler())
        queue.enqueue(ctx("1.1"))

        result = worker.run_once()

        assert result is True
        assert queue.counts() == {"FAILED": 1}
        assert ("add", "C1", "1.1", "x") in client.calls
        # Nothing may stay RUNNING, or the next job on that thread never claims.
        queue.enqueue(ctx("1.2", "1.1"))
        assert worker.run_once() is True


class TestRunOnceSilent:
    def test_silence_result_gets_zipper_marker_and_leaves_as_done(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True, silent=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert queue.counts() == {"COMPLETED": 1}
        assert ("add", "C1", "1.1", "zipper_mouth_face") in client.calls
        assert ("add", "C1", "1.1", "white_check_mark") not in client.calls


class TestRunOnceWatch:
    """A watch-queued request is not done; a done mark also hides it from the catch-up scan."""

    def test_request_handed_to_watch_keeps_the_watch_marker(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True, watching=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert ("add", "C1", "1.1", WATCH_MARK_EMOJI) in client.calls
        assert ("add", "C1", "1.1", "white_check_mark") not in client.calls

    def test_leaves_queue_as_done(self, database) -> None:
        """Only the mark stays incomplete; leaving the job queued makes the worker redo it."""
        handler = FakeHandler(outcome=HandleOutcome(ok=True, watching=True))
        worker, queue, _client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert queue.counts() == {"COMPLETED": 1}

    def test_silence_takes_priority_over_watching(self, database) -> None:
        """A request that gets no reply has nothing to watch."""
        handler = FakeHandler(outcome=HandleOutcome(ok=True, silent=True, watching=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert ("add", "C1", "1.1", SILENT_MARK_EMOJI) in client.calls
        assert ("add", "C1", "1.1", WATCH_MARK_EMOJI) not in client.calls

    def test_a_buried_job_gets_no_watch_marker(self, database) -> None:
        """A mag mark on a buried message is never removed, so catch-up keeps re-picking that thread."""
        handler = FakeHandler(outcome=HandleOutcome(ok=True, watching=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        representative = ctx("1.1")
        buried = ctx("1.2", "1.1")
        worker._skip_groups[representative.key] = [buried]
        queue.enqueue(representative)

        worker.run_once()

        assert ("add", "C1", "1.1", WATCH_MARK_EMOJI) in client.calls
        assert ("add", "C1", "1.2", "white_check_mark") in client.calls
        assert ("add", "C1", "1.2", WATCH_MARK_EMOJI) not in client.calls

    def test_failure_does_not_attach_watch_marker(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=False, failure="터짐", watching=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert ("add", "C1", "1.1", "x") in client.calls
        assert ("add", "C1", "1.1", WATCH_MARK_EMOJI) not in client.calls


class TestHeartbeat:
    def test_heartbeat_is_refreshed_while_processing(self, database) -> None:
        blocking = BlockingHandler()
        settings = RuntimeSettings(heartbeat_interval_sec=0.01)
        worker, queue, _client = make_worker(database=database, handler=blocking, settings=settings)
        queue.enqueue(ctx("1.1"))

        thread = threading.Thread(target=worker.run_once)
        thread.start()
        assert blocking.entered_event.wait(timeout=2)

        row = queue._fetch_all("SELECT heartbeat_ts FROM jobs WHERE id = 1", ())[0]
        first_ts = row["heartbeat_ts"]

        deadline = time.time() + 2
        updated = False
        while time.time() < deadline:
            row = queue._fetch_all("SELECT heartbeat_ts FROM jobs WHERE id = 1", ())[0]
            if row["heartbeat_ts"] > first_ts:
                updated = True
                break
            time.sleep(0.01)

        blocking.release()
        thread.join(timeout=2)

        assert updated is True

    def test_returns_without_waiting_heartbeat_interval_when_job_ends(self, database) -> None:
        settings = RuntimeSettings(heartbeat_interval_sec=3.0)
        worker, queue, _client = make_worker(
            database=database, settings=settings, sleep=time.sleep
        )
        queue.enqueue(ctx("1.1"))

        started = time.monotonic()
        worker.run_once()

        assert time.monotonic() - started < 1.0

    def test_the_injected_sleep_is_also_used_for_the_heartbeat_standby(self, database) -> None:
        settings = RuntimeSettings(heartbeat_interval_sec=7.5)
        waited: list[float] = []
        worker, queue, _client = make_worker(database=database, settings=settings, sleep=waited.append)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert set(waited) <= {STOP_POLL_SEC}


class TestReclaim:
    def test_reverts_the_markers_of_a_reverted_job_and_a_failed_job_separately(self, database) -> None:
        from slack_cli_agent.core.worker import Worker

        requeued_ctx = ctx("1.1")
        failed_ctx = ctx("2.1")
        fake_queue = FakeReclaimQueue(
            result=ReclaimResult(requeued=[requeued_ctx], failed=[failed_ctx])
        )
        settings = RuntimeSettings()
        heartbeat = WorkerHeartbeat(fake_queue, settings)
        client = FakeSlackClient()
        markers = ReactionMarker(client)

        worker = Worker(
            queue=SqliteJobQueue(database),
            handler=FakeHandler(),
            heartbeat=heartbeat,
            catchup=FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[])),
            markers=markers,
            settings=settings,
        )

        result = worker.reclaim()

        assert result.requeued == [requeued_ctx]
        assert result.failed == [failed_ctx]
        # Back in the queue, so the reaction has to go back to waiting too.
        assert ("remove", "C1", "1.1", "eyes") in client.calls
        assert ("add", "C1", "1.1", "hourglass") in client.calls
        assert ("add", "C1", "2.1", "x") in client.calls

    def test_job_being_processed_is_excluded_from_reclaim_targets(self, database) -> None:
        """Requeuing a running job attaches a second engine; negative stale_sec makes all RUNNING look stale."""

        class in_progress_reclaim:
            def __init__(self) -> None:
                self.worker: Any = None
                self.result: ReclaimResult | None = None

            def handle(self, ctx: RequestContext) -> HandleOutcome:
                self.result = self.worker.reclaim()
                return HandleOutcome(ok=True)

        handler = in_progress_reclaim()
        worker, queue, _client = make_worker(
            database=database,
            handler=handler,
            settings=RuntimeSettings(heartbeat_interval_sec=0.01, heartbeat_stale_sec=-1000),
        )
        handler.worker = worker
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert handler.result is not None
        assert handler.result.total == 0
        # A requeue would change the holder and drop this attempt's completion.
        assert queue.counts() == {"COMPLETED": 1}

    def test_a_job_left_by_another_process_is_reclaimed_as_is(self, database) -> None:
        worker, queue, _client = make_worker(
            database=database,
            settings=RuntimeSettings(heartbeat_interval_sec=0.01, heartbeat_stale_sec=-1000),
        )
        queue.enqueue(ctx("1.1"))
        queue.claim_next("죽은워커")

        result = worker.reclaim()

        assert [c.ts for c in result.requeued] == ["1.1"]

    def test_message_being_watched_is_not_changed_to_the_standby_marker(self, database) -> None:
        """A waiting mark on a watched message makes it look both watched and queued."""
        from slack_cli_agent.core.worker import Worker

        class watch_stub:
            def active_watch(self, channel: str, msg_ts: str) -> bool:
                return (channel, msg_ts) == ("C1", "1.1")

        requeued_ctx = ctx("1.1")
        fake_queue = FakeReclaimQueue(result=ReclaimResult(requeued=[requeued_ctx], failed=[]))
        settings = RuntimeSettings()
        client = FakeSlackClient()

        worker = Worker(
            queue=SqliteJobQueue(database),
            handler=FakeHandler(),
            heartbeat=WorkerHeartbeat(fake_queue, settings),
            catchup=FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[])),
            markers=ReactionMarker(client),
            settings=settings,
            watch_jobs=watch_stub(),
        )
        worker.reclaim()

        assert ("add", "C1", "1.1", "mag") in client.calls
        assert ("add", "C1", "1.1", "hourglass") not in client.calls

    def test_without_a_watch_it_is_the_standby_marker_as_is(self, database) -> None:
        from slack_cli_agent.core.worker import Worker

        class no_watch:
            def active_watch(self, channel: str, msg_ts: str) -> bool:
                return False

        fake_queue = FakeReclaimQueue(result=ReclaimResult(requeued=[ctx("1.1")], failed=[]))
        settings = RuntimeSettings()
        client = FakeSlackClient()

        worker = Worker(
            queue=SqliteJobQueue(database),
            handler=FakeHandler(),
            heartbeat=WorkerHeartbeat(fake_queue, settings),
            catchup=FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[])),
            markers=ReactionMarker(client),
            settings=settings,
            watch_jobs=no_watch(),
        )
        worker.reclaim()

        assert ("add", "C1", "1.1", "hourglass") in client.calls


class TestCatchUpDedup:
    def test_representative_item_already_standing_by_in_queue_does_not_enter_queue(self, database) -> None:
        worker, queue, _client = make_worker(database=database)
        queue.enqueue(ctx("1.1", "T1"))  # already pending

        report = CatchupReport(missed=[ctx("1.1", "T1")], skipped=[], unchecked_channels=[])
        worker._catchup = FakeCatchup(report)

        worker.catch_up(["C1"])

        assert len(queue.pending()) == 1

    def test_the_representative_item_running_now_does_not_enter_the_queue(self, database) -> None:
        release = threading.Event()
        entered = threading.Event()

        @dataclass
        class SlowHandler:
            def handle(self, ctx: RequestContext) -> HandleOutcome:
                entered.set()
                release.wait(timeout=5)
                return HandleOutcome(ok=True)

        worker, queue, _client = make_worker(database=database, handler=SlowHandler())
        queue.enqueue(ctx("1.1", "T1"))

        thread = threading.Thread(target=worker.run_once)
        thread.start()
        assert entered.wait(timeout=2)

        report = CatchupReport(missed=[ctx("1.1", "T1")], skipped=[], unchecked_channels=[])
        worker._catchup = FakeCatchup(report)

        result = worker.catch_up(["C1"])

        release.set()
        thread.join(timeout=2)

        assert result.missed == []
        assert queue.pending() == []

    def test_catchup_does_not_rerun_item_that_came_in_and_ended_via_socket(self, database) -> None:
        """Catch-up can refind a socket-handled message; the completed (channel, message_ts) row blocks it."""
        handler = FakeHandler(outcome=HandleOutcome(ok=True))
        worker, queue, _client = make_worker(database=database, handler=handler)
        assert queue.enqueue(ctx("1.1", "T1")) is True  # socket path
        assert worker.run_once() is True

        worker._catchup = FakeCatchup(
            CatchupReport(missed=[ctx("1.1", "T1")], skipped=[], unchecked_channels=[])
        )
        worker.catch_up(["C1"])

        assert queue.pending() == []
        assert worker.run_once() is False
        assert [c.ts for c in handler.received] == ["1.1"]

    def test_item_put_in_first_by_catchup_is_not_put_in_again_by_socket_event(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True))
        worker, queue, _client = make_worker(database=database, handler=handler)
        worker._catchup = FakeCatchup(
            CatchupReport(missed=[ctx("1.1", "T1")], skipped=[], unchecked_channels=[])
        )
        worker.catch_up(["C1"])

        # IngressService._store goes through this same queue.enqueue.
        assert queue.enqueue(ctx("1.1", "T1")) is False
        assert worker.run_once() is True
        assert worker.run_once() is False
        assert [c.ts for c in handler.received] == ["1.1"]

    def test_skipped_does_not_enter_the_queue(self, database) -> None:
        worker, queue, _client = make_worker(database=database)
        rep = ctx("1.2", "T1")
        skip = ctx("1.1", "T1")
        report = CatchupReport(missed=[rep], skipped=[skip], unchecked_channels=[])
        worker._catchup = FakeCatchup(report)

        worker.catch_up(["C1"])

        pending_tss = {j.context.ts for j in queue.pending()}
        assert pending_tss == {"1.2"}

    def test_when_the_representative_is_handled_the_buried_items_receive_the_same_marker(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True))
        worker, _queue, client = make_worker(database=database, handler=handler)
        rep = ctx("1.2", "T1")
        skip = ctx("1.1", "T1")
        report = CatchupReport(missed=[rep], skipped=[skip], unchecked_channels=[])
        worker._catchup = FakeCatchup(report)

        worker.catch_up(["C1"])
        worker.run_once()

        assert ("add", "C1", "1.2", "white_check_mark") in client.calls
        assert ("add", "C1", "1.1", "white_check_mark") in client.calls


class TestQueueRepresentativeGrouping:
    """Of queued requests on the same thread only the newest runs; the rest only get marks."""

    def test_three_items_in_same_thread_process_one_and_leave_two_markers(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        for i in range(3):
            queue.enqueue(ctx(f"1.{i}", "T1"))
            time.sleep(0.001)

        assert worker.run_once() is True

        assert [c.ts for c in handler.received] == ["1.2"]
        assert ("add", "C1", "1.2", "white_check_mark") in client.calls
        assert ("add", "C1", "1.1", "white_check_mark") in client.calls
        assert ("add", "C1", "1.0", "white_check_mark") in client.calls
        assert queue.counts() == {"COMPLETED": 3}

    def test_buried_item_of_silent_representative_gets_zipper_marker(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True, silent=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.0", "T1"))
        time.sleep(0.001)
        queue.enqueue(ctx("1.1", "T1"))

        worker.run_once()

        assert ("add", "C1", "1.1", "zipper_mouth_face") in client.calls
        assert ("add", "C1", "1.0", "zipper_mouth_face") in client.calls


class TestShutdown:
    def test_shutting_down_returns_running_jobs_to_standby(self, database) -> None:
        release = threading.Event()
        entered = threading.Event()

        @dataclass
        class SlowHandler:
            def handle(self, ctx: RequestContext) -> HandleOutcome:
                entered.set()
                release.wait(timeout=5)
                return HandleOutcome(ok=True)

        worker, queue, client = make_worker(database=database, handler=SlowHandler())
        queue.enqueue(ctx("1.1"))

        thread = threading.Thread(target=worker.run_once)
        thread.start()
        assert entered.wait(timeout=2)

        worker.shutdown()

        assert queue.counts() == {"QUEUED": 1}
        assert ("remove", "C1", "1.1", "eyes") in client.calls
        assert ("add", "C1", "1.1", "hourglass") in client.calls

        release.set()
        thread.join(timeout=2)


class TestBuriedItemsFollowEvenIfRepresentativeFiltered:
    def test_item_buried_under_already_standing_by_representative_gets_same_marker(self, database) -> None:
        """Dropping buried requests when the leader is filtered leaves them unmarked, so catch-up re-picks them."""
        handler = FakeHandler(outcome=HandleOutcome(ok=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        rep = ctx("1.2", "T1")
        skip = ctx("1.1", "T1")
        # Stand in for the ingress path having enqueued it already.
        queue.enqueue(rep)
        worker._catchup = FakeCatchup(
            CatchupReport(missed=[rep], skipped=[skip], unchecked_channels=[])
        )

        worker.catch_up(["C1"])
        worker.run_once()

        assert ("add", "C1", "1.2", "white_check_mark") in client.calls
        assert ("add", "C1", "1.1", "white_check_mark") in client.calls


class TestInflightInProgressCount:
    """Without an inflight count, shutdown returns at once and the in-progress reply never reaches Slack."""

    def test_count_is_1_while_processing(self, database) -> None:
        seen: list[int] = []

        class observing_handler(FakeHandler):
            def handle(self, context):
                seen.append(worker.inflight.count)
                return super().handle(context)

        worker, queue, _client = make_worker(database=database, handler=observing_handler())
        queue.enqueue(ctx("1"))
        worker.run_once()
        assert seen == [1]

    def test_returns_to_0_when_processing_ends(self, database) -> None:
        worker, queue, _client = make_worker(database=database)
        queue.enqueue(ctx("1"))
        worker.run_once()
        assert worker.inflight.count == 0

    def test_returns_to_0_even_if_handler_raises(self, database) -> None:
        class exception_handler(FakeHandler):
            def handle(self, context):
                raise RuntimeError("처리 실패")

        worker, queue, _client = make_worker(database=database, handler=exception_handler())
        queue.enqueue(ctx("1"))
        worker.run_once()
        assert worker.inflight.count == 0


class TestEmptyQueueWait:
    """Without an idle wait inside the worker, an empty queue is polled in a tight loop and burns a core."""

    def test_with_nothing_to_pick_it_waits(self, database) -> None:
        settings = RuntimeSettings(heartbeat_interval_sec=0.01)
        waited_time: list[float] = []
        worker, _queue, _client = make_worker(
            database=database, settings=settings, sleep=waited_time.append,
        )
        halt = [False, False, True]
        worker.run_forever(lambda: halt.pop(0))
        # The heartbeat thread sleeps on the same call, so only the idle-queue
        # value tells the two apart.
        idle_times = [t for t in waited_time if t == settings.queue_idle_sleep_sec]
        assert idle_times == [settings.queue_idle_sleep_sec] * 2

    def test_with_something_to_pick_it_does_not_wait(self, database) -> None:
        """Sleeping while work remains delays the reply by that much."""
        waited_time: list[float] = []
        worker, queue, _client = make_worker(database=database, sleep=waited_time.append)
        queue.enqueue(ctx("1.0"))
        queue.enqueue(ctx("2.0"))
        halt = [False, False, True]
        worker.run_forever(lambda: halt.pop(0))
        assert RuntimeSettings().queue_idle_sleep_sec not in waited_time

    def test_if_told_to_stop_not_even_one_round_runs(self, database) -> None:
        """If a shutting-down process claims one more job, that job stays held."""
        handler = FakeHandler()
        worker, queue, _client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.0"))
        worker.run_forever(lambda: True)
        assert handler.received == []

    def test_loop_does_not_end_even_on_exception(self, database) -> None:
        """If one failure ends the loop, that worker never processes anything again."""
        worker, queue, _client = make_worker(database=database, handler=RaisingHandler())
        queue.enqueue(ctx("1.0"))
        queue.enqueue(ctx("2.0"))
        halt = [False, False, True]
        worker.run_forever(lambda: halt.pop(0))
        # Both were claimed: the first one's exception did not end the loop.
        assert queue.claim_next("other") is None


class TestCatchupRevivesFailedItems:
    """A row that failed keeps occupying `(channel, message_ts)`, so even when catch-up
    finds an unanswered mention the registration is silently ignored and that
    request never gets an answer.
    """

    def test_done_that_did_not_take_sets_no_marker(self, database) -> None:
        """A late result from an old worker marking completion on the request of the
        attempt now running makes it look finished to the user while it still runs.
        """
        worker, queue, client = make_worker(database=database)
        queue.enqueue(ctx("1.1", "T1"))
        old_attempt = queue.claim_next("죽은워커")
        assert old_attempt is not None
        queue.reclaim_stale(deadline=time.time() + 1, max_attempts=9)
        assert queue.claim_next("산워커") is not None
        client.calls.clear()

        worker._finish(old_attempt, old_attempt.context, HandleOutcome(ok=True))

        assert client.calls == []

    def test_failed_representative_item_is_registered_again(self, database) -> None:
        worker, queue, _client = make_worker(database=database)
        queue.enqueue(ctx("1.1", "T1"))
        job = queue.claim_next("w")
        assert job is not None
        queue.complete(job.id, ok=False, failure="엔진 오류", lease=job.lease)

        report = CatchupReport(missed=[ctx("1.1", "T1")], skipped=[], unchecked_channels=[])
        worker._catchup = FakeCatchup(report)
        accepted = worker.catch_up(["C1"])

        assert [c.ts for c in accepted.missed] == ["1.1"]
        assert [j.context.ts for j in queue.pending()] == ["1.1"]

    def test_item_past_attempt_limit_is_not_revived(self, database) -> None:
        settings = RuntimeSettings(heartbeat_interval_sec=0.01, job_max_attempts=1)
        worker, queue, _client = make_worker(database=database, settings=settings)
        queue.enqueue(ctx("1.1", "T1"))
        job = queue.claim_next("w")
        assert job is not None
        queue.complete(job.id, ok=False, failure="엔진 오류", lease=job.lease)

        report = CatchupReport(missed=[ctx("1.1", "T1")], skipped=[], unchecked_channels=[])
        worker._catchup = FakeCatchup(report)
        accepted = worker.catch_up(["C1"])

        assert accepted.missed == []
        assert queue.pending() == []

    def test_done_item_is_not_revived(self, database) -> None:
        worker, queue, _client = make_worker(database=database)
        queue.enqueue(ctx("1.1", "T1"))
        job = queue.claim_next("w")
        assert job is not None
        queue.complete(job.id, ok=True, lease=job.lease)

        report = CatchupReport(missed=[ctx("1.1", "T1")], skipped=[], unchecked_channels=[])
        worker._catchup = FakeCatchup(report)
        assert worker.catch_up(["C1"]).missed == []


class TestUnfinishedCatchupRevisited:
    """When Slack returns an empty channel history, requests in that span are not
    caught; giving up after one failure leaves them unhandled on every path.
    """

    def test_puts_requests_found_on_a_second_look_in_the_queue(self, database) -> None:
        from slack_cli_agent.reliability.catchup import RetryStatus

        catchup = FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[]))
        catchup.retry_statuses = [RetryStatus(channel="C1", stuck_sec=0.0, alert=False, missed=(ctx("9.1", "T9"),))]
        worker, queue, _client = make_worker(database=database, catchup=catchup)

        worker.retry_catchup()

        assert [job.context.ts for job in queue.pending()] == ["9.1"]

    def test_does_not_enqueue_again_item_already_standing_by(self, database) -> None:
        from slack_cli_agent.reliability.catchup import RetryStatus

        catchup = FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[]))
        catchup.retry_statuses = [RetryStatus(channel="C1", stuck_sec=0.0, alert=False, missed=(ctx("9.1", "T9"),))]
        worker, queue, _client = make_worker(database=database, catchup=catchup)
        queue.enqueue(ctx("9.1", "T9"))

        worker.retry_catchup()

        assert len(queue.pending()) == 1

    def test_returns_state_as_is(self, database) -> None:
        from slack_cli_agent.reliability.catchup import RetryStatus

        catchup = FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[]))
        blocked_item = RetryStatus(channel="C9", stuck_sec=3600.0, alert=True)
        catchup.retry_statuses = [blocked_item]
        worker, _queue, _client = make_worker(database=database, catchup=catchup)

        assert worker.retry_catchup() == [blocked_item]


class TestAcceptsCatchupWindow:

    def test_a_given_window_is_used_as_is(self, database) -> None:
        catchup = FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[]))
        worker, _queue, _client = make_worker(database=database, catchup=catchup)

        worker.catch_up(["C1"], window_sec=9999.0)

        assert catchup.calls == [(["C1"], 9999.0)]

    def test_omitted_uses_config_value(self, database) -> None:
        catchup = FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[]))
        settings = RuntimeSettings(heartbeat_interval_sec=0.01, catchup_window_sec=777.0)
        worker, _queue, _client = make_worker(database=database, catchup=catchup, settings=settings)

        worker.catch_up(["C1"])

        assert catchup.calls == [(["C1"], 777.0)]


class concurrency_measuring_handler:
    """Double that measures how many requests are in flight at once; releases them together once the cap is reached."""

    def __init__(self, expected: int, timeout: float = 5.0) -> None:
        self._lock = threading.Lock()
        self._expected = expected
        self._timeout = timeout
        self._gate = threading.Event()
        self.peak_concurrency = 0
        self.entry = 0
        self.done = 0
        self._current = 0

    def handle(self, ctx: RequestContext) -> HandleOutcome:
        with self._lock:
            self._current += 1
            self.entry += 1
            self.peak_concurrency = max(self.peak_concurrency, self._current)
            if self._current >= self._expected:
                self._gate.set()
        self._gate.wait(self._timeout)
        with self._lock:
            self._current -= 1
            self.done += 1
        return HandleOutcome(ok=True)


class TestConcurrentProcessingLimit:
    """A single serial worker makes requests in different threads wait on each other; max_concurrent is the cap."""

    #: Cap so a defect that never fires the event cannot hang the test. The
    #: passing path never reaches it.
    _deadline_sec = 10.0

    @pytest.fixture
    def thread_errors(self) -> Iterator[list[str]]:
        # A request thread that dies before handle() leaves the peak one short,
        # which reads as a cap the worker never honoured. The hook names it.
        collected: list[str] = []
        previous = threading.excepthook

        def record(args: threading.ExceptHookArgs) -> None:
            collected.append(f"{args.thread.name if args.thread else '?'}: {args.exc_type.__name__}: {args.exc_value}")

        threading.excepthook = record
        try:
            yield collected
        finally:
            threading.excepthook = previous

    def _until_all_three_enter(self, handler: Any, count: int) -> Callable[[], bool]:
        closing = time.monotonic() + self._deadline_sec
        return lambda: handler.entry >= count or time.monotonic() > closing

    def _until_both_finish(self, handler: Any, count: int) -> Callable[[], bool]:
        """With a cap of 1 two cannot enter at once; counted as complete."""
        closing = time.monotonic() + self._deadline_sec
        return lambda: handler.done >= count or time.monotonic() > closing

    def test_processes_concurrently_up_to_upper_bound(self, database, thread_errors: list[str]) -> None:
        # On a slow runner the first two drain under the default idle sleep
        # before the third arrives, so the wait cap tracks the test deadline.
        handler = concurrency_measuring_handler(expected=3, timeout=self._deadline_sec)
        settings = RuntimeSettings(heartbeat_interval_sec=0.01, max_concurrent=3)
        worker, queue, _client = make_worker(database=database, handler=handler, settings=settings)
        for i in range(3):
            queue.enqueue(ctx(f"{i}.0", thread=f"t{i}"))
        # Not bounded by poll count: one empty poll would end the loop before
        # the third job is claimed.
        worker.run_forever(self._until_all_three_enter(handler, 3))

        assert not thread_errors, f"요청 스레드가 예외로 죽었다 : {thread_errors}"
        assert handler.entry == 3, f"{self._deadline_sec}초 안에 3개가 다 들어오지 않았다 : 진입 {handler.entry}"
        assert handler.peak_concurrency == 3

    def test_does_not_exceed_upper_bound(self, database) -> None:
        handler = concurrency_measuring_handler(expected=2, timeout=0.3)
        settings = RuntimeSettings(heartbeat_interval_sec=0.01, max_concurrent=1)
        worker, queue, _client = make_worker(
            database=database, handler=handler, settings=settings
        )
        for i in range(2):
            queue.enqueue(ctx(f"{i}.0", thread=f"t{i}"))
        worker.run_forever(self._until_both_finish(handler, 2))
        assert handler.peak_concurrency == 1

    def test_before_returning_it_waits_for_the_items_in_progress(self, database) -> None:
        """Without waiting, a request that was mid-shutdown keeps only its in-progress mark and nobody finishes it."""

        class late_finishing_handler:
            def __init__(self) -> None:
                self.finished = False

            def handle(self, ctx: RequestContext) -> HandleOutcome:
                time.sleep(0.2)
                self.finished = True
                return HandleOutcome(ok=True)

        handler = late_finishing_handler()
        settings = RuntimeSettings(heartbeat_interval_sec=0.01, max_concurrent=2)
        worker, queue, _client = make_worker(
            database=database, handler=handler, settings=settings
        )
        queue.enqueue(ctx("1.0"))
        halt = [False, True]
        worker.run_forever(lambda: halt.pop(0) if halt else True)
        assert handler.finished


class TestCheckAndLimitUsedSeparately:
    """Ingress checks and worker requests share the same concurrency cap."""

    def test_when_the_review_uses_all_slots_no_request_is_picked_up(self, database, tmp_path) -> None:
        from slack_cli_agent.core.slots import FileSlots

        handler = FakeHandler()
        settings = RuntimeSettings(heartbeat_interval_sec=0.01, max_concurrent=2, queue_idle_sleep_sec=0.01)
        # Another process (ingress) holds every slot.
        review = FileSlots(tmp_path / "slots", 2)
        held = [review.acquire(timeout=0), review.acquire(timeout=0)]
        own = FileSlots(tmp_path / "slots", 2)
        own.poll_sec = 0.01
        worker, queue, _client = make_worker(database=database, handler=handler, settings=settings, slots=own)
        queue.enqueue(ctx("1.0"))

        turns = [False] * 3 + [True]
        worker.run_forever(lambda: turns.pop(0))
        assert handler.received == []

        review.release(held.pop())
        turns = [False] * 20 + [True]
        worker.run_forever(lambda: turns.pop(0) if turns else True)
        assert [c.ts for c in handler.received] == ["1.0"]
        review.release(held.pop())


class TestCatchupAlsoGoesThroughAdminCommandVerdict:
    """A !ping recovered by catch-up must be judged as an admin command, as on the socket path, not
    sent to the model."""

    def _command_verdict(self, tmp_path: Path, body_to_process: set[str], sending: list[Any], markers=None):
        from slack_cli_agent.admin.admission import AdminAdmission
        from slack_cli_agent.admin.command import AdminResult

        class stub_router:
            def matches(self, text: str) -> bool:
                return text in body_to_process

            def dispatch(self, text, ctx):
                return AdminResult(message="pong") if text in body_to_process else None

        return AdminAdmission(
            router=stub_router(),
            context_builder=admin_context(tmp_path),
            reply=lambda channel, thread_ts, message: sending.append(message),
            markers=markers,
        )

    def _request(self, ts: str, text: str) -> RequestContext:
        return RequestContext(channel="C1", user="U1", ts=ts, thread_ts="1.0", text=text)

    def test_reclaimed_admin_command_does_not_enter_the_queue(self, database, tmp_path: Path) -> None:
        sending: list[Any] = []
        command = self._request("1.1", "!ping")
        worker, queue, _ = make_worker(
            database=database,
            catchup=FakeCatchup(CatchupReport(missed=[command], skipped=[], unchecked_channels=[])),
            admin=self._command_verdict(tmp_path, {"!ping"}, sending),
        )
        report = worker.catch_up(["C1"])
        assert queue.pending() == []
        assert sending == ["pong"]
        assert report.missed == []

    def test_a_non_command_goes_into_the_queue_as_is(self, database, tmp_path: Path) -> None:
        sending: list[Any] = []
        general = self._request("1.2", "오늘 일정 알려줘")
        worker, queue, _ = make_worker(
            database=database,
            catchup=FakeCatchup(CatchupReport(missed=[general], skipped=[], unchecked_channels=[])),
            admin=self._command_verdict(tmp_path, {"!ping"}, sending),
        )
        report = worker.catch_up(["C1"])
        assert [job.context.ts for job in queue.pending()] == ["1.2"]
        assert sending == []
        assert [c.ts for c in report.missed] == ["1.2"]

    def test_attaches_the_done_marker_to_a_reclaimed_admin_command(self, database, tmp_path: Path) -> None:
        """It never enters the queue so _finish does not run; without the marker the next catch-up would run the
        command again.

        AdminAdmission sets the marker, leaving the same trace as the socket path.
        """
        sending: list[Any] = []
        client = FakeSlackClient()
        command = self._request("1.1", "!ping")
        worker, _queue, _ = make_worker(
            database=database,
            catchup=FakeCatchup(CatchupReport(missed=[command], skipped=[], unchecked_channels=[])),
            admin=self._command_verdict(tmp_path, {"!ping"}, sending, markers=ReactionMarker(client)),
        )
        worker.catch_up(["C1"])
        assert ("add", "C1", "1.1", "white_check_mark") in client.calls

    def test_request_buried_behind_admin_command_also_gets_marker(self, database, tmp_path: Path) -> None:
        """If the representative is an admin command, nobody finishes the buried requests of that thread."""
        sending: list[Any] = []
        command = self._request("1.5", "!ping")
        buried_state = self._request("1.4", "이전 질문")
        worker, _queue, client = make_worker(
            database=database,
            catchup=FakeCatchup(
                CatchupReport(missed=[command], skipped=[buried_state], unchecked_channels=[])
            ),
            admin=self._command_verdict(tmp_path, {"!ping"}, sending),
        )
        worker.catch_up(["C1"])
        assert ("add", "C1", "1.4", "white_check_mark") in client.calls

    def test_retry_catchup_also_goes_through_verdict(self, database, tmp_path: Path) -> None:
        sending: list[Any] = []
        command = self._request("1.6", "!ping")
        catchup = FakeCatchup(
            CatchupReport(missed=[], skipped=[], unchecked_channels=[]),
            retry_statuses=[RetryStatus(channel="C1", stuck_sec=1.0, alert=False, missed=(command,))],
        )
        worker, queue, _ = make_worker(
            database=database, catchup=catchup, admin=self._command_verdict(tmp_path, {"!ping"}, sending)
        )
        worker.retry_catchup()
        assert queue.pending() == []
        assert sending == ["pong"]

    def test_a_verdict_blowing_up_does_not_hand_over_to_the_model(self, database, tmp_path: Path) -> None:
        """dispatch can fail after already running part of the command; handing it to the
        model would repeat that side effect.
        """
        from slack_cli_agent.admin.admission import AdminAdmission

        class raising_router:
            def matches(self, text: str) -> bool:
                return True

            def dispatch(self, text, ctx):
                raise RuntimeError("판정 실패")

        client = FakeSlackClient()
        verdict = AdminAdmission(
            router=raising_router(),
            context_builder=admin_context(tmp_path),
            reply=lambda channel, thread_ts, message: None,
            markers=ReactionMarker(client),
        )
        worker, queue, _ = make_worker(
            database=database,
            catchup=FakeCatchup(
                CatchupReport(missed=[self._request("1.7", "!ping")], skipped=[], unchecked_channels=[])
            ),
            admin=verdict,
        )
        worker.catch_up(["C1"])
        assert queue.pending() == []
        assert ("add", "C1", "1.7", "x") in client.calls

    def test_without_a_judge_everything_is_queued_as_before(self, database) -> None:
        command = self._request("1.3", "!ping")
        worker, queue, _ = make_worker(
            database=database,
            catchup=FakeCatchup(CatchupReport(missed=[command], skipped=[], unchecked_channels=[])),
        )
        worker.catch_up(["C1"])
        assert [job.context.ts for job in queue.pending()] == ["1.3"]


class TestRunOnceSilentReason:
    def test_silence_reason_present_attaches_that_emoji(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True, silent=True, silent_reason="감사"))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert queue.counts() == {"COMPLETED": 1}
        assert ("add", "C1", "1.1", "bow") in client.calls
        assert ("add", "C1", "1.1", "zipper_mouth_face") not in client.calls


class TestRunOncePostFailure:
    """The engine's turn finished; only Slack refused the answer."""

    def _run(self, database):
        handler = FakeHandler(outcome=HandleOutcome(ok=True, post_failed=True, failure="게시 실패 : 끊김"))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))
        worker.run_once()
        return queue, client

    def test_job_remains_as_done_not_engine_failure(self, database) -> None:
        queue, _ = self._run(database)

        assert queue.counts() == {"COMPLETED": 1}

    def test_does_not_run_the_engine_again_even_on_re_entry(self, database) -> None:
        queue, _ = self._run(database)

        assert queue.enqueue(ctx("1.1")) is False

    def test_a_failure_marker_is_attached_to_a_question(self, database) -> None:
        _, client = self._run(database)

        assert ("add", "C1", "1.1", "x") in client.calls
        assert ("add", "C1", "1.1", "white_check_mark") not in client.calls
