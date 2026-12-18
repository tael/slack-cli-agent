"""The shared test worker keeps its heartbeat paced by the interval, not by a no-op sleep."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from test_worker import ctx, make_worker

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.ports import HandleOutcome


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
