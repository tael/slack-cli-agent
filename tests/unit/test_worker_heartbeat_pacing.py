"""The heartbeat thread keeps its interval and outlives a failed write."""

from __future__ import annotations

import logging
import sqlite3
import threading
from dataclasses import dataclass, field

from test_worker import ctx, make_worker

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.ports import HandleOutcome
from slack_cli_agent.engine.turn_cancel import register_kill

WAIT_SEC = 5.0


@dataclass
class LingeringHandler:
    def handle(self, context: RequestContext) -> HandleOutcome:
        threading.Event().wait(0.2)
        return HandleOutcome(ok=True)


def test_the_default_test_worker_paces_the_heartbeat_by_its_interval(database) -> None:
    worker, queue, _client = make_worker(
        database=database, handler=LingeringHandler(),
        settings=RuntimeSettings(heartbeat_interval_sec=5.0),
    )
    beats: list[int] = []
    queue.heartbeat = lambda job_id, lease: beats.append(job_id)
    queue.enqueue(ctx("1.1"))

    worker.run_once()

    assert beats == []


@dataclass
class FirstBeatFails:
    """Stands in for the queue write: the first beat hits a locked database, later ones pass."""

    beats: list[int] = field(default_factory=list)
    failed: threading.Event = field(default_factory=threading.Event)
    recovered: threading.Event = field(default_factory=threading.Event)

    def __call__(self, job_id: int, lease: str) -> None:
        self.beats.append(job_id)
        if len(self.beats) == 1:
            self.failed.set()
            raise sqlite3.OperationalError("database is locked")
        self.recovered.set()


@dataclass
class WaitingHandler:
    """Holds the turn until `until` is set and records whether that happened in time."""

    until: threading.Event
    reached: bool = False

    def handle(self, context: RequestContext) -> HandleOutcome:
        self.reached = self.until.wait(WAIT_SEC)
        return HandleOutcome(ok=True)


@dataclass
class StoppedAfterFailureHandler:
    """Asks for a user stop only once the beat has failed, then waits for the engine kill."""

    failed: threading.Event
    request_stop: threading.Event = field(default_factory=threading.Event)
    killed: threading.Event = field(default_factory=threading.Event)
    was_killed: bool = False

    def handle(self, context: RequestContext) -> HandleOutcome:
        register_kill(self.killed.set)
        if self.failed.wait(WAIT_SEC):
            self.request_stop.set()
        self.was_killed = self.killed.wait(WAIT_SEC)
        return HandleOutcome(ok=True)


def test_a_failed_beat_is_logged_and_retried_at_the_next_interval(database, caplog) -> None:
    beat = FirstBeatFails()
    handler = WaitingHandler(until=beat.recovered)
    worker, queue, _client = make_worker(database=database, handler=handler)
    queue.heartbeat = beat
    queue.enqueue(ctx("1.1"))

    with caplog.at_level(logging.WARNING, logger="slack_cli_agent.core.worker"):
        worker.run_once()

    assert handler.reached
    failures = [r for r in caplog.records if "생존 표시 저장 실패" in r.getMessage()]
    assert len(failures) == 1
    assert failures[0].exc_info is not None


def test_a_user_stop_still_ends_the_turn_after_a_failed_beat(database) -> None:
    beat = FirstBeatFails()
    handler = StoppedAfterFailureHandler(failed=beat.failed)
    worker, queue, _client = make_worker(database=database, handler=handler)
    queue.heartbeat = beat
    queue.stop_requested = lambda job_id, lease: handler.request_stop.is_set()
    queue.enqueue(ctx("1.1"))

    worker.run_once()

    assert handler.was_killed
