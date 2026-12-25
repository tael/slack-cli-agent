"""A user stop of one running job ends that job's engine processes and nothing else."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

import pytest
from test_worker import ctx, make_worker

from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.ports import HandleOutcome
from slack_cli_agent.engine.turn_cancel import register_kill
from slack_cli_agent.jobs.ports import JobStatus
from slack_cli_agent.slack.reactions import USER_STOPPED_REASON

WAIT_SEC = 5.0


@dataclass
class EngineLikeHandler:
    """Registers a kill for each turn the way a spawn site does, then waits to be killed or released."""

    killed: dict[str, threading.Event] = field(default_factory=dict)
    entered: dict[str, threading.Event] = field(default_factory=dict)
    released: threading.Event = field(default_factory=threading.Event)

    def prepare(self, *tss: str) -> None:
        for ts in tss:
            self.killed[ts] = threading.Event()
            self.entered[ts] = threading.Event()

    def handle(self, context: RequestContext) -> HandleOutcome:
        kill = self.killed[context.ts]
        register_kill(kill.set)
        self.entered[context.ts].set()
        while not (kill.is_set() or self.released.is_set()):
            self.released.wait(0.01)
        if kill.is_set():
            return HandleOutcome(ok=True, silent=True, silent_reason=USER_STOPPED_REASON)
        return HandleOutcome(ok=True)


def run_in_thread(worker) -> threading.Thread:
    thread = threading.Thread(target=worker.run_once)
    thread.start()
    return thread


def test_a_stop_kills_that_job_only_and_completes_it_silently(database) -> None:
    handler = EngineLikeHandler()
    handler.prepare("1.1", "2.1")
    worker, queue, client = make_worker(database=database, handler=handler)
    queue.enqueue(ctx("1.1"))
    queue.enqueue(ctx("2.1"))
    first = run_in_thread(worker)
    assert handler.entered["1.1"].wait(WAIT_SEC)
    second = run_in_thread(worker)
    assert handler.entered["2.1"].wait(WAIT_SEC)

    assert queue.request_stop("C1", "1.1", "U1") is True
    assert handler.killed["1.1"].wait(WAIT_SEC)
    first.join(WAIT_SEC)

    assert not handler.killed["2.1"].is_set()
    handler.released.set()
    second.join(WAIT_SEC)
    assert queue.counts().get(JobStatus.COMPLETED.value) == 2
    assert queue.counts().get(JobStatus.FAILED.value, 0) == 0
    added = [call for call in client.calls if call[0] == "add" and call[2] == "1.1"]
    assert [call[3] for call in added][-1] == "black_square_for_stop"
    assert not any(call[0] == "add" and call[3] == "x" for call in client.calls)


def test_a_job_that_was_not_stopped_is_left_alone(database) -> None:
    handler = EngineLikeHandler()
    handler.prepare("1.1")
    worker, queue, _client = make_worker(database=database, handler=handler)
    queue.enqueue(ctx("1.1"))
    thread = run_in_thread(worker)
    assert handler.entered["1.1"].wait(WAIT_SEC)

    assert queue.request_stop("C1", "9.9", "U1") is False
    handler.released.set()
    thread.join(WAIT_SEC)

    assert not handler.killed["1.1"].is_set()


def test_shutdown_completes_a_stopped_job_instead_of_requeueing_it(database) -> None:
    handler = EngineLikeHandler()
    handler.prepare("1.1", "2.1")
    worker, queue, client = make_worker(database=database, handler=handler)
    queue.enqueue(ctx("1.1"))
    queue.enqueue(ctx("2.1"))
    first = run_in_thread(worker)
    assert handler.entered["1.1"].wait(WAIT_SEC)
    second = run_in_thread(worker)
    assert handler.entered["2.1"].wait(WAIT_SEC)
    worker._heartbeat_wait = lambda stop, _sec: stop.wait(WAIT_SEC)
    queue.request_stop("C1", "1.1", "U1")

    worker.shutdown()

    handler.released.set()
    first.join(WAIT_SEC)
    second.join(WAIT_SEC)
    assert queue.counts().get(JobStatus.COMPLETED.value) == 1
    assert queue.counts().get(JobStatus.QUEUED.value) == 1
    assert ("add", "C1", "1.1", "black_square_for_stop") in client.calls


@pytest.mark.parametrize(
    ("restart_requested", "expected_mark"), [(False, "black_square_for_stop"), (True, "white_check_mark")],
)
def test_shutdown_marks_merged_messages_like_the_representative(
    database, monkeypatch: pytest.MonkeyPatch, restart_requested: bool, expected_mark: str,
) -> None:
    handler = EngineLikeHandler()
    handler.prepare("1.2")
    worker, queue, client = make_worker(database=database, handler=handler)
    queue.enqueue(ctx("1.1", "1.0"))
    queue.enqueue(ctx("1.2", "1.0"))
    thread = run_in_thread(worker)
    assert handler.entered["1.2"].wait(WAIT_SEC)
    worker._heartbeat_wait = lambda stop, _sec: stop.wait(WAIT_SEC)
    if restart_requested:
        monkeypatch.setattr(worker, "_requester_job", lambda: next(iter(worker._running.values())))
    else:
        assert queue.request_stop("C1", "1.0", "U1") is True

    worker.shutdown()

    handler.released.set()
    thread.join(WAIT_SEC)
    for ts in ("1.1", "1.2"):
        assert [call[3] for call in client.calls if call[0] == "add" and call[2] == ts][-1] == expected_mark
    assert ("remove", "C1", "1.1", "hourglass") in client.calls


def test_shutdown_leaves_merged_messages_of_a_requeued_job_unmarked(database) -> None:
    handler = EngineLikeHandler()
    handler.prepare("1.2")
    worker, queue, client = make_worker(database=database, handler=handler)
    queue.enqueue(ctx("1.1", "1.0"))
    queue.enqueue(ctx("1.2", "1.0"))
    thread = run_in_thread(worker)
    assert handler.entered["1.2"].wait(WAIT_SEC)

    worker.shutdown()

    handler.released.set()
    thread.join(WAIT_SEC)
    assert queue.counts().get(JobStatus.QUEUED.value) == 1
    assert not any(call[2] == "1.1" for call in client.calls)
