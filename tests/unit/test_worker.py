"""Queue-consuming worker: queue state transitions, reaction marks, catch-up dedup."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from test_admin_admission import 관리맥락

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.ports import HandleOutcome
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
    sleep=lambda s: None,
    now=time.time,
    heartbeat_queue=None,
    admin=None,
    active=None,
    slots=None,
):
    from slack_cli_agent.core.worker import Worker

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
    return worker, queue, client


class TestRunOnceEmpty:
    def test_큐가_비었으면_False_를_돌려주고_처리기를_안_부른다(self, database) -> None:
        handler = FakeHandler()
        worker, _queue, _client = make_worker(database=database, handler=handler)

        assert worker.run_once() is False
        assert handler.received == []


class TestActiveRegistry:
    def test_처리하는_동안_레지스트리에_담기고_끝나면_빠진다(self, database) -> None:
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
    def test_작업을_집으면_처리기에_맥락이_넘어가고_성공완료가_불린다(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True))
        worker, queue, _client = make_worker(database=database, handler=handler, now=lambda: 1000.0)
        original = ctx("1.1")
        queue.enqueue(original)

        assert worker.run_once() is True

        assert handler.received == [original.with_first_reaction(1000.0)]
        assert queue.counts() == {"COMPLETED": 1}

    def test_처리를_시작하면_첫_반응_시각이_맥락에_찍힌다(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True))
        worker, queue, _client = make_worker(database=database, handler=handler, now=lambda: 1000.0)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert len(handler.received) == 1
        assert handler.received[0].first_reaction_at == 1000.0

    def test_이미_찍힌_첫_반응_시각은_재처리때_밀리지_않는다(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True))
        worker, queue, _client = make_worker(database=database, handler=handler, now=lambda: 2000.0)
        queue.enqueue(ctx("1.1").with_first_reaction(1500.0))

        worker.run_once()

        assert handler.received[0].first_reaction_at == 1500.0

    def test_성공하면_처리_표식과_완료_표식이_남는다(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert ("add", "C1", "1.1", "eyes") in client.calls
        assert ("add", "C1", "1.1", "white_check_mark") in client.calls

    def test_작업을_잡으면_대기_표식을_뗀다(self, database) -> None:
        """A leftover hourglass from ingress makes a running job look like it is still waiting."""
        worker, queue, client = make_worker(database=database)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert ("remove", "C1", "1.1", "hourglass") in client.calls


class TestRunOnceFailure:
    def test_실패면_완료가_False와_사유로_불리고_x_표식이_남는다(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=False, failure="엔진 오류"))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert queue.counts() == {"FAILED": 1}
        assert ("add", "C1", "1.1", "x") in client.calls


class TestRunOnceException:
    def test_처리기가_예외를_내도_워커가_죽지않고_작업이_실패로_완료된다(self, database) -> None:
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
    def test_침묵_결과는_입다문_표식이_달리고_완료로_빠진다(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True, silent=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert queue.counts() == {"COMPLETED": 1}
        assert ("add", "C1", "1.1", "zipper_mouth_face") in client.calls
        assert ("add", "C1", "1.1", "white_check_mark") not in client.calls


class TestRunOnceWatch:
    """A watch-queued request is not done; a done mark also hides it from the catch-up scan."""

    def test_감시로_넘긴_요청은_감시_표식이_남는다(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True, watching=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert ("add", "C1", "1.1", WATCH_MARK_EMOJI) in client.calls
        assert ("add", "C1", "1.1", "white_check_mark") not in client.calls

    def test_큐에서는_완료로_빠진다(self, database) -> None:
        """Only the mark stays incomplete; leaving the job queued makes the worker redo it."""
        handler = FakeHandler(outcome=HandleOutcome(ok=True, watching=True))
        worker, queue, _client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert queue.counts() == {"COMPLETED": 1}

    def test_침묵이_감시보다_우선한다(self, database) -> None:
        """A request that gets no reply has nothing to watch."""
        handler = FakeHandler(outcome=HandleOutcome(ok=True, silent=True, watching=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert ("add", "C1", "1.1", SILENT_MARK_EMOJI) in client.calls
        assert ("add", "C1", "1.1", WATCH_MARK_EMOJI) not in client.calls

    def test_묻힌_건에는_감시_표식을_안_단다(self, database) -> None:
        """A mag mark on a buried message is never removed, so catch-up keeps re-picking that thread."""
        handler = FakeHandler(outcome=HandleOutcome(ok=True, watching=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        대표 = ctx("1.1")
        묻힌 = ctx("1.2", "1.1")
        worker._skip_groups[대표.key] = [묻힌]
        queue.enqueue(대표)

        worker.run_once()

        assert ("add", "C1", "1.1", WATCH_MARK_EMOJI) in client.calls
        assert ("add", "C1", "1.2", "white_check_mark") in client.calls
        assert ("add", "C1", "1.2", WATCH_MARK_EMOJI) not in client.calls

    def test_실패하면_감시_표식을_안_단다(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=False, failure="터짐", watching=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert ("add", "C1", "1.1", "x") in client.calls
        assert ("add", "C1", "1.1", WATCH_MARK_EMOJI) not in client.calls


class TestHeartbeat:
    def test_처리_중_heartbeat가_갱신된다(self, database) -> None:
        blocking = BlockingHandler()
        settings = RuntimeSettings(heartbeat_interval_sec=0.01)
        worker, queue, _client = make_worker(
            database=database, handler=blocking, settings=settings, sleep=time.sleep
        )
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

    def test_작업이_끝나면_하트비트_간격을_기다리지_않고_돌아온다(self, database) -> None:
        settings = RuntimeSettings(heartbeat_interval_sec=3.0)
        worker, queue, _client = make_worker(
            database=database, settings=settings, sleep=time.sleep
        )
        queue.enqueue(ctx("1.1"))

        started = time.monotonic()
        worker.run_once()

        assert time.monotonic() - started < 1.0

    def test_주입한_sleep_은_하트비트_대기에도_쓰인다(self, database) -> None:
        settings = RuntimeSettings(heartbeat_interval_sec=7.5)
        waited: list[float] = []
        worker, queue, _client = make_worker(
            database=database, settings=settings, sleep=waited.append
        )
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert set(waited) <= {7.5}


class TestReclaim:
    def test_되돌려진_작업과_실패한_작업의_표식을_각각_되돌린다(self, database) -> None:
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

    def test_처리_중인_작업은_회수_대상에서_빠진다(self, database) -> None:
        """Requeuing a running job attaches a second engine; negative stale_sec makes all RUNNING look stale."""

        class 처리중회수:
            def __init__(self) -> None:
                self.worker: Any = None
                self.결과: ReclaimResult | None = None

            def handle(self, ctx: RequestContext) -> HandleOutcome:
                self.결과 = self.worker.reclaim()
                return HandleOutcome(ok=True)

        handler = 처리중회수()
        worker, queue, _client = make_worker(
            database=database,
            handler=handler,
            settings=RuntimeSettings(heartbeat_interval_sec=0.01, heartbeat_stale_sec=-1000),
        )
        handler.worker = worker
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert handler.결과 is not None
        assert handler.결과.total == 0
        # A requeue would change the holder and drop this attempt's completion.
        assert queue.counts() == {"COMPLETED": 1}

    def test_다른_프로세스가_두고_간_작업은_그대로_회수한다(self, database) -> None:
        worker, queue, _client = make_worker(
            database=database,
            settings=RuntimeSettings(heartbeat_interval_sec=0.01, heartbeat_stale_sec=-1000),
        )
        queue.enqueue(ctx("1.1"))
        queue.claim_next("죽은워커")

        result = worker.reclaim()

        assert [c.ts for c in result.requeued] == ["1.1"]

    def test_감시_중인_메시지는_대기_표식으로_안_바꾼다(self, database) -> None:
        """A waiting mark on a watched message makes it look both watched and queued."""
        from slack_cli_agent.core.worker import Worker

        class 감시대역:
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
            watch_jobs=감시대역(),
        )
        worker.reclaim()

        assert ("add", "C1", "1.1", "mag") in client.calls
        assert ("add", "C1", "1.1", "hourglass") not in client.calls

    def test_감시가_없으면_그대로_대기_표식이다(self, database) -> None:
        from slack_cli_agent.core.worker import Worker

        class 감시없음:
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
            watch_jobs=감시없음(),
        )
        worker.reclaim()

        assert ("add", "C1", "1.1", "hourglass") in client.calls


class TestCatchUpDedup:
    def test_큐에_이미_대기중인_대표건은_큐에_안_들어간다(self, database) -> None:
        worker, queue, _client = make_worker(database=database)
        queue.enqueue(ctx("1.1", "T1"))  # already pending

        report = CatchupReport(missed=[ctx("1.1", "T1")], skipped=[], unchecked_channels=[])
        worker._catchup = FakeCatchup(report)

        worker.catch_up(["C1"])

        assert len(queue.pending()) == 1

    def test_지금_실행중인_대표건은_큐에_안_들어간다(self, database) -> None:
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

    def test_소켓으로_들어와_끝난_건은_캐치업이_다시_돌리지_않는다(self, database) -> None:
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

    def test_캐치업이_먼저_넣은_건은_소켓_이벤트가_다시_넣지_않는다(self, database) -> None:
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

    def test_skipped는_큐에_안_들어간다(self, database) -> None:
        worker, queue, _client = make_worker(database=database)
        rep = ctx("1.2", "T1")
        skip = ctx("1.1", "T1")
        report = CatchupReport(missed=[rep], skipped=[skip], unchecked_channels=[])
        worker._catchup = FakeCatchup(report)

        worker.catch_up(["C1"])

        pending_tss = {j.context.ts for j in queue.pending()}
        assert pending_tss == {"1.2"}

    def test_대표건이_처리되면_묻힌_건도_같은_표식을_받는다(self, database) -> None:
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


class TestQueue대표건묶음:
    """Of queued requests on the same thread only the newest runs; the rest only get marks."""

    def test_같은_스레드_3건은_1건_처리_2건_표식만_남는다(self, database) -> None:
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

    def test_침묵_대표건의_묻힌_건은_입다문_표식을_받는다(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True, silent=True))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.0", "T1"))
        time.sleep(0.001)
        queue.enqueue(ctx("1.1", "T1"))

        worker.run_once()

        assert ("add", "C1", "1.1", "zipper_mouth_face") in client.calls
        assert ("add", "C1", "1.0", "zipper_mouth_face") in client.calls


class TestShutdown:
    def test_종료하면_실행중_작업을_대기로_되돌린다(self, database) -> None:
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


class Test대표건이_걸러져도_묻힌_건은_따라간다:
    def test_이미_대기중인_대표건에_묻힌_건도_같은_표식을_받는다(self, database) -> None:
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


class TestInflight진행중건수:
    """Without an inflight count, shutdown returns at once and the in-progress reply never reaches Slack."""

    def test_처리_중에는_건수가_1이다(self, database) -> None:
        seen: list[int] = []

        class 관찰핸들러(FakeHandler):
            def handle(self, context):
                seen.append(worker.inflight.count)
                return super().handle(context)

        worker, queue, _client = make_worker(database=database, handler=관찰핸들러())
        queue.enqueue(ctx("1"))
        worker.run_once()
        assert seen == [1]

    def test_처리가_끝나면_0으로_돌아온다(self, database) -> None:
        worker, queue, _client = make_worker(database=database)
        queue.enqueue(ctx("1"))
        worker.run_once()
        assert worker.inflight.count == 0

    def test_처리기가_예외를_내도_0으로_돌아온다(self, database) -> None:
        class 예외핸들러(FakeHandler):
            def handle(self, context):
                raise RuntimeError("처리 실패")

        worker, queue, _client = make_worker(database=database, handler=예외핸들러())
        queue.enqueue(ctx("1"))
        worker.run_once()
        assert worker.inflight.count == 0


class Test빈큐대기:
    """Without an idle wait inside the worker, an empty queue is polled in a tight loop and burns a core."""

    def test_집을것이_없으면_기다린다(self, database) -> None:
        settings = RuntimeSettings(heartbeat_interval_sec=0.01)
        기다린시간: list[float] = []
        worker, _queue, _client = make_worker(
            database=database, settings=settings, sleep=기다린시간.append,
        )
        멈춤 = [False, False, True]
        worker.run_forever(lambda: 멈춤.pop(0))
        # The heartbeat thread sleeps on the same call, so only the idle-queue
        # value tells the two apart.
        쉰횟수 = [t for t in 기다린시간 if t == settings.queue_idle_sleep_sec]
        assert 쉰횟수 == [settings.queue_idle_sleep_sec] * 2

    def test_집을것이_있으면_안_기다린다(self, database) -> None:
        """Sleeping while work remains delays the reply by that much."""
        기다린시간: list[float] = []
        worker, queue, _client = make_worker(database=database, sleep=기다린시간.append)
        queue.enqueue(ctx("1.0"))
        queue.enqueue(ctx("2.0"))
        멈춤 = [False, False, True]
        worker.run_forever(lambda: 멈춤.pop(0))
        assert RuntimeSettings().queue_idle_sleep_sec not in 기다린시간

    def test_멈추라면_한_회차도_안_돈다(self, database) -> None:
        """If a shutting-down process claims one more job, that job stays held."""
        handler = FakeHandler()
        worker, queue, _client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.0"))
        worker.run_forever(lambda: True)
        assert handler.received == []

    def test_예외가_나도_반복이_끝나지_않는다(self, database) -> None:
        """If one failure ends the loop, that worker never processes anything again."""
        worker, queue, _client = make_worker(database=database, handler=RaisingHandler())
        queue.enqueue(ctx("1.0"))
        queue.enqueue(ctx("2.0"))
        멈춤 = [False, False, True]
        worker.run_forever(lambda: 멈춤.pop(0))
        # Both were claimed: the first one's exception did not end the loop.
        assert queue.claim_next("other") is None


class Test캐치업이_실패건을_되살린다:
    """실패로 끝난 건을 캐치업이 다시 등록하는가.

    실패한 행이 `(channel, message_ts)` 를 계속 차지하면, 캐치업이 미응답
    멘션을 찾아내도 등록이 조용히 무시된다. 그 요청은 답을 못 받은 채로
    영영 남는다.
    """

    def test_안_먹힌_완료는_표식을_안_단다(self, database) -> None:
        """옛 워커의 늦은 결과가 지금 도는 시도의 요청에 완료 표식을 달면,
        사용자에게는 끝난 것으로 보이는데 실제로는 아직 돌고 있다."""
        worker, queue, client = make_worker(database=database)
        queue.enqueue(ctx("1.1", "T1"))
        옛시도 = queue.claim_next("죽은워커")
        assert 옛시도 is not None
        queue.reclaim_stale(deadline=time.time() + 1, max_attempts=9)
        assert queue.claim_next("산워커") is not None
        client.calls.clear()

        worker._finish(옛시도, 옛시도.context, HandleOutcome(ok=True))

        assert client.calls == []

    def test_실패한_대표건은_다시_등록된다(self, database) -> None:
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

    def test_시도상한을_넘긴건은_되살리지_않는다(self, database) -> None:
        """계속 실패하는 요청을 캐치업이 매번 되살리면 끝나지 않는다."""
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

    def test_완료된건은_되살리지_않는다(self, database) -> None:
        worker, queue, _client = make_worker(database=database)
        queue.enqueue(ctx("1.1", "T1"))
        job = queue.claim_next("w")
        assert job is not None
        queue.complete(job.id, ok=True, lease=job.lease)

        report = CatchupReport(missed=[ctx("1.1", "T1")], skipped=[], unchecked_channels=[])
        worker._catchup = FakeCatchup(report)
        assert worker.catch_up(["C1"]).missed == []


class Test마치지못한캐치업을다시본다:
    """슬랙이 채널 기록을 빈 목록으로 주면 그 구간의 요청이 안 잡힌다.

    한 번 실패하고 끝내면 그 요청들은 어느 경로에서도 처리되지 않는다.
    원본은 건강 점검이 돌 때마다 다시 봤다.
    """

    def test_다시_보아_찾은_요청을_큐에_넣는다(self, database) -> None:
        from slack_cli_agent.reliability.catchup import RetryStatus

        catchup = FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[]))
        catchup.retry_statuses = [RetryStatus(channel="C1", stuck_sec=0.0, alert=False, missed=(ctx("9.1", "T9"),))]
        worker, queue, _client = make_worker(database=database, catchup=catchup)

        worker.retry_catchup()

        assert [job.context.ts for job in queue.pending()] == ["9.1"]

    def test_이미_대기중인_건은_다시_안_넣는다(self, database) -> None:
        from slack_cli_agent.reliability.catchup import RetryStatus

        catchup = FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[]))
        catchup.retry_statuses = [RetryStatus(channel="C1", stuck_sec=0.0, alert=False, missed=(ctx("9.1", "T9"),))]
        worker, queue, _client = make_worker(database=database, catchup=catchup)
        queue.enqueue(ctx("9.1", "T9"))

        worker.retry_catchup()

        assert len(queue.pending()) == 1

    def test_상태를_그대로_돌려준다(self, database) -> None:
        """오래 못 본 채널을 사람에게 알릴지는 호출부가 정한다."""
        from slack_cli_agent.reliability.catchup import RetryStatus

        catchup = FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[]))
        막힌것 = RetryStatus(channel="C9", stuck_sec=3600.0, alert=True)
        catchup.retry_statuses = [막힌것]
        worker, _queue, _client = make_worker(database=database, catchup=catchup)

        assert worker.retry_catchup() == [막힌것]


class Test캐치업창을받는다:
    """끊겼던 시간이 기본 창보다 길면 그만큼 넓게 봐야 그 구간이 잡힌다."""

    def test_창을_주면_그대로_쓴다(self, database) -> None:
        catchup = FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[]))
        worker, _queue, _client = make_worker(database=database, catchup=catchup)

        worker.catch_up(["C1"], window_sec=9999.0)

        assert catchup.calls == [(["C1"], 9999.0)]

    def test_안_주면_설정값을_쓴다(self, database) -> None:
        catchup = FakeCatchup(CatchupReport(missed=[], skipped=[], unchecked_channels=[]))
        settings = RuntimeSettings(heartbeat_interval_sec=0.01, catchup_window_sec=777.0)
        worker, _queue, _client = make_worker(database=database, catchup=catchup, settings=settings)

        worker.catch_up(["C1"])

        assert catchup.calls == [(["C1"], 777.0)]


class 동시계측핸들러:
    """동시에 몇 건이 처리 중인지 재는 대역. 상한만큼 모이면 함께 풀어준다."""

    def __init__(self, expected: int, timeout: float = 5.0) -> None:
        self._lock = threading.Lock()
        self._expected = expected
        self._timeout = timeout
        self._gate = threading.Event()
        self.동시최대 = 0
        self.진입 = 0
        self.완료 = 0
        self._현재 = 0

    def handle(self, ctx: RequestContext) -> HandleOutcome:
        with self._lock:
            self._현재 += 1
            self.진입 += 1
            self.동시최대 = max(self.동시최대, self._현재)
            if self._현재 >= self._expected:
                self._gate.set()
        self._gate.wait(self._timeout)
        with self._lock:
            self._현재 -= 1
            self.완료 += 1
        return HandleOutcome(ok=True)


class Test동시처리상한:
    """A single serial worker makes requests in different threads wait on each other; max_concurrent is the cap."""

    #: Cap so a defect that never fires the event cannot hang the test. The
    #: passing path never reaches it.
    _마감초 = 10.0

    def _세_건이_다_진입할_때까지(self, handler: Any, 건수: int) -> Callable[[], bool]:
        마감 = time.monotonic() + self._마감초
        return lambda: handler.진입 >= 건수 or time.monotonic() > 마감

    def _두_건이_다_끝날_때까지(self, handler: Any, 건수: int) -> Callable[[], bool]:
        """상한이 1이면 둘이 동시에 진입할 수 없다. 완료로 센다."""
        마감 = time.monotonic() + self._마감초
        return lambda: handler.완료 >= 건수 or time.monotonic() > 마감

    def test_상한만큼_동시에_처리한다(self, database) -> None:
        # On a slow runner the first two drain under the default idle sleep
        # before the third arrives, so the wait cap tracks the test deadline.
        handler = 동시계측핸들러(expected=3, timeout=self._마감초)
        settings = RuntimeSettings(heartbeat_interval_sec=0.01, max_concurrent=3)
        # A no-op sleep turns each heartbeat loop into a tight write loop; under
        # xdist load two of them kept the third claim's BEGIN IMMEDIATE waiting
        # for 5-9 s (66k-92k heartbeats), past the deadline. Real sleep paces them.
        worker, queue, _client = make_worker(
            database=database, handler=handler, settings=settings, sleep=time.sleep
        )
        for i in range(3):
            queue.enqueue(ctx(f"{i}.0", thread=f"t{i}"))
        # Not bounded by poll count: one empty poll would end the loop before
        # the third job is claimed.
        worker.run_forever(self._세_건이_다_진입할_때까지(handler, 3))
        assert handler.동시최대 == 3

    def test_상한을_넘지_않는다(self, database) -> None:
        handler = 동시계측핸들러(expected=2, timeout=0.3)
        settings = RuntimeSettings(heartbeat_interval_sec=0.01, max_concurrent=1)
        worker, queue, _client = make_worker(
            database=database, handler=handler, settings=settings
        )
        for i in range(2):
            queue.enqueue(ctx(f"{i}.0", thread=f"t{i}"))
        worker.run_forever(self._두_건이_다_끝날_때까지(handler, 2))
        assert handler.동시최대 == 1

    def test_반환하기_전에_처리_중인_건을_기다린다(self, database) -> None:
        """안 기다리면 종료 중이던 건이 처리 표식만 남고 아무도 끝내지 않는다."""

        class 늦게끝나는핸들러:
            def __init__(self) -> None:
                self.끝났다 = False

            def handle(self, ctx: RequestContext) -> HandleOutcome:
                time.sleep(0.2)
                self.끝났다 = True
                return HandleOutcome(ok=True)

        handler = 늦게끝나는핸들러()
        settings = RuntimeSettings(heartbeat_interval_sec=0.01, max_concurrent=2)
        worker, queue, _client = make_worker(
            database=database, handler=handler, settings=settings
        )
        queue.enqueue(ctx("1.0"))
        멈춤 = [False, True]
        worker.run_forever(lambda: 멈춤.pop(0) if 멈춤 else True)
        assert handler.끝났다


class Test점검과_상한을_나눠_쓴다:
    """Ingress checks and worker requests share the same concurrency cap."""

    def test_점검이_자리를_다_쓰면_요청을_집지_않는다(self, database, tmp_path) -> None:
        from slack_cli_agent.core.slots import FileSlots

        handler = FakeHandler()
        settings = RuntimeSettings(heartbeat_interval_sec=0.01, max_concurrent=2)
        # Another process (ingress) holds every slot.
        review = FileSlots(tmp_path / "slots", 2)
        held = [review.acquire(timeout=0), review.acquire(timeout=0)]
        worker, queue, _client = make_worker(
            database=database, handler=handler, settings=settings,
            slots=FileSlots(tmp_path / "slots", 2),
        )
        queue.enqueue(ctx("1.0"))

        turns = [False] * 3 + [True]
        worker.run_forever(lambda: turns.pop(0))
        assert handler.received == []

        review.release(held.pop())
        turns = [False] * 20 + [True]
        worker.run_forever(lambda: turns.pop(0) if turns else True)
        assert [c.ts for c in handler.received] == ["1.0"]
        review.release(held.pop())


class Test캐치업도_관리_명령_판정을_거친다:
    """A !ping recovered by catch-up must be judged as an admin command, as on the socket path, not
    sent to the model."""

    def _명령판정(self, tmp_path: Path, 처리할본문: set[str], 보냄: list[Any], markers=None):
        from slack_cli_agent.admin.admission import AdminAdmission
        from slack_cli_agent.admin.command import AdminResult

        class 대역라우터:
            def matches(self, text: str) -> bool:
                return text in 처리할본문

            def dispatch(self, text, ctx):
                return AdminResult(message="pong") if text in 처리할본문 else None

        return AdminAdmission(
            router=대역라우터(),
            context_builder=관리맥락(tmp_path),
            reply=lambda channel, thread_ts, message: 보냄.append(message),
            markers=markers,
        )

    def _요청(self, ts: str, text: str) -> RequestContext:
        return RequestContext(channel="C1", user="U1", ts=ts, thread_ts="1.0", text=text)

    def test_회수한_관리_명령은_큐에_안_들어간다(self, database, tmp_path: Path) -> None:
        보냄: list[Any] = []
        명령 = self._요청("1.1", "!ping")
        worker, queue, _ = make_worker(
            database=database,
            catchup=FakeCatchup(CatchupReport(missed=[명령], skipped=[], unchecked_channels=[])),
            admin=self._명령판정(tmp_path, {"!ping"}, 보냄),
        )
        report = worker.catch_up(["C1"])
        assert queue.pending() == []
        assert 보냄 == ["pong"]
        assert report.missed == []

    def test_명령이_아닌_것은_그대로_큐에_들어간다(self, database, tmp_path: Path) -> None:
        보냄: list[Any] = []
        일반 = self._요청("1.2", "오늘 일정 알려줘")
        worker, queue, _ = make_worker(
            database=database,
            catchup=FakeCatchup(CatchupReport(missed=[일반], skipped=[], unchecked_channels=[])),
            admin=self._명령판정(tmp_path, {"!ping"}, 보냄),
        )
        report = worker.catch_up(["C1"])
        assert [job.context.ts for job in queue.pending()] == ["1.2"]
        assert 보냄 == []
        assert [c.ts for c in report.missed] == ["1.2"]

    def test_회수한_관리_명령에_완료_표식을_단다(self, database, tmp_path: Path) -> None:
        """It never enters the queue so _finish does not run; without the marker the next catch-up would run the
        command again.

        AdminAdmission sets the marker, leaving the same trace as the socket path.
        """
        보냄: list[Any] = []
        client = FakeSlackClient()
        명령 = self._요청("1.1", "!ping")
        worker, _queue, _ = make_worker(
            database=database,
            catchup=FakeCatchup(CatchupReport(missed=[명령], skipped=[], unchecked_channels=[])),
            admin=self._명령판정(tmp_path, {"!ping"}, 보냄, markers=ReactionMarker(client)),
        )
        worker.catch_up(["C1"])
        assert ("add", "C1", "1.1", "white_check_mark") in client.calls

    def test_관리_명령_뒤에_묻힌_요청도_표식을_받는다(self, database, tmp_path: Path) -> None:
        """대표가 관리 명령이면 그 스레드의 묻힌 요청을 아무도 안 끝낸다."""
        보냄: list[Any] = []
        명령 = self._요청("1.5", "!ping")
        묻힘 = self._요청("1.4", "이전 질문")
        worker, _queue, client = make_worker(
            database=database,
            catchup=FakeCatchup(
                CatchupReport(missed=[명령], skipped=[묻힘], unchecked_channels=[])
            ),
            admin=self._명령판정(tmp_path, {"!ping"}, 보냄),
        )
        worker.catch_up(["C1"])
        assert ("add", "C1", "1.4", "white_check_mark") in client.calls

    def test_재시도_캐치업도_판정을_거친다(self, database, tmp_path: Path) -> None:
        """첫 조회가 실패한 뒤 재시도에서 찾은 관리 명령이 모델로 갔다."""
        보냄: list[Any] = []
        명령 = self._요청("1.6", "!ping")
        catchup = FakeCatchup(
            CatchupReport(missed=[], skipped=[], unchecked_channels=[]),
            retry_statuses=[RetryStatus(channel="C1", stuck_sec=1.0, alert=False, missed=(명령,))],
        )
        worker, queue, _ = make_worker(
            database=database, catchup=catchup, admin=self._명령판정(tmp_path, {"!ping"}, 보냄)
        )
        worker.retry_catchup()
        assert queue.pending() == []
        assert 보냄 == ["pong"]

    def test_판정이_터지면_모델로_안_넘긴다(self, database, tmp_path: Path) -> None:
        """dispatch 가 명령 일부를 이미 실행한 뒤 터질 수 있다. 모델로 넘기면
        그 부작용이 두 번 일어난다 (코덱스 리뷰)."""
        from slack_cli_agent.admin.admission import AdminAdmission

        class 터지는라우터:
            def matches(self, text: str) -> bool:
                return True

            def dispatch(self, text, ctx):
                raise RuntimeError("판정 실패")

        client = FakeSlackClient()
        판정 = AdminAdmission(
            router=터지는라우터(),
            context_builder=관리맥락(tmp_path),
            reply=lambda channel, thread_ts, message: None,
            markers=ReactionMarker(client),
        )
        worker, queue, _ = make_worker(
            database=database,
            catchup=FakeCatchup(
                CatchupReport(missed=[self._요청("1.7", "!ping")], skipped=[], unchecked_channels=[])
            ),
            admin=판정,
        )
        worker.catch_up(["C1"])
        assert queue.pending() == []
        assert ("add", "C1", "1.7", "x") in client.calls

    def test_판정기가_없으면_예전처럼_전부_큐에_넣는다(self, database) -> None:
        """조립이 주입을 빠뜨려도 요청이 사라지지는 않는다."""
        명령 = self._요청("1.3", "!ping")
        worker, queue, _ = make_worker(
            database=database,
            catchup=FakeCatchup(CatchupReport(missed=[명령], skipped=[], unchecked_channels=[])),
        )
        worker.catch_up(["C1"])
        assert [job.context.ts for job in queue.pending()] == ["1.3"]


class TestRunOnceSilentReason:
    def test_침묵_사유가_있으면_그_이모지를_단다(self, database) -> None:
        handler = FakeHandler(outcome=HandleOutcome(ok=True, silent=True, silent_reason="감사"))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert queue.counts() == {"COMPLETED": 1}
        assert ("add", "C1", "1.1", "bow") in client.calls
        assert ("add", "C1", "1.1", "zipper_mouth_face") not in client.calls


class Test긴턴_진행_안내:
    """Drives _heartbeat_loop with a fake clock and sleep, so nothing really waits."""

    def _돌린다(self, database, *, 비트: int, notify, **설정):
        from types import SimpleNamespace

        clock = [1000.0]
        stop = threading.Event()
        beats = [0]

        def sleep(sec: float) -> None:
            clock[0] += sec
            beats[0] += 1
            if beats[0] >= 비트:
                stop.set()

        settings = RuntimeSettings(heartbeat_interval_sec=5, **설정)
        worker, _queue, _client = make_worker(
            database=database, settings=settings, sleep=sleep, now=lambda: clock[0]
        )
        worker._notify = notify
        worker._queue = SimpleNamespace(heartbeat=lambda job_id, lease: None)
        worker._started_at[7] = 1000.0
        # The loop checks stop_event only after sleeping, so the last sleep ends it.
        worker._heartbeat_loop(7, "lease", stop, "C9", "9.9")
        return worker

    @staticmethod
    def _기다린다(sent: list, 개수: int) -> None:
        deadline = time.time() + 2
        while len(sent) < 개수 and time.time() < deadline:
            time.sleep(0.01)
        time.sleep(0.05)

    def test_임계를_넘으면_한_번_보내고_반복_간격마다_다시_보낸다(self, database) -> None:
        from slack_cli_agent.observability.notices import NoticeCatalog

        sent: list[tuple[str, str, str]] = []
        self._돌린다(
            database, 비트=100, notify=lambda c, t, x: sent.append((c, t, x)),
            long_turn_notice_sec=150, long_turn_notice_repeat_sec=300,
        )
        self._기다린다(sent, 2)

        assert len(sent) == 2
        assert all(c == "C9" and t == "9.9" for c, t, _ in sent)
        assert NoticeCatalog().is_notice(sent[0][2])

    def test_임계_미만이면_안_보낸다(self, database) -> None:
        sent: list[tuple[str, str, str]] = []
        self._돌린다(
            database, 비트=20, notify=lambda c, t, x: sent.append((c, t, x)),
            long_turn_notice_sec=150, long_turn_notice_repeat_sec=300,
        )
        self._기다린다(sent, 1)

        assert sent == []

    def test_반복_간격이_0이면_한_번만_보낸다(self, database) -> None:
        sent: list[tuple[str, str, str]] = []
        self._돌린다(
            database, 비트=200, notify=lambda c, t, x: sent.append((c, t, x)),
            long_turn_notice_sec=150, long_turn_notice_repeat_sec=0,
        )
        self._기다린다(sent, 2)

        assert len(sent) == 1

    def test_notify가_None이면_하트비트만_돈다(self, database) -> None:
        worker = self._돌린다(
            database, 비트=100, notify=None,
            long_turn_notice_sec=150, long_turn_notice_repeat_sec=300,
        )

        assert worker._notify is None

    def test_게시가_예외를_던져도_하트비트는_계속된다(self, database) -> None:
        calls: list[int] = []

        def boom(c: str, t: str, x: str) -> None:
            calls.append(1)
            raise RuntimeError("슬랙 장애")

        self._돌린다(
            database, 비트=100, notify=boom,
            long_turn_notice_sec=150, long_turn_notice_repeat_sec=300,
        )
        self._기다린다(calls, 2)

        assert len(calls) == 2


class TestRunOnce게시실패:
    """The engine's turn finished; only Slack refused the answer."""

    def _run(self, database):
        handler = FakeHandler(outcome=HandleOutcome(ok=True, post_failed=True, failure="게시 실패 : 끊김"))
        worker, queue, client = make_worker(database=database, handler=handler)
        queue.enqueue(ctx("1.1"))
        worker.run_once()
        return queue, client

    def test_작업은_엔진_실패가_아니라_완료로_남는다(self, database) -> None:
        queue, _ = self._run(database)

        assert queue.counts() == {"COMPLETED": 1}

    def test_다시_들어와도_엔진을_다시_돌리지_않는다(self, database) -> None:
        queue, _ = self._run(database)

        assert queue.enqueue(ctx("1.1")) is False

    def test_질문에는_실패_표식을_단다(self, database) -> None:
        _, client = self._run(database)

        assert ("add", "C1", "1.1", "x") in client.calls
        assert ("add", "C1", "1.1", "white_check_mark") not in client.calls
