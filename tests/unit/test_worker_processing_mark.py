"""A job the worker marks gets the processing mark before the handler starts.

The pipeline adds no mark of its own, so a job whose mark the worker put on
only after handling would sit unmarked through transcription and the engine
turn.
"""

from __future__ import annotations

from typing import Any

from test_worker import ctx, make_worker

from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.ports import HandleOutcome


class CallsAtHandle:
    def __init__(self) -> None:
        self.client: Any = None
        self.calls_seen: list[tuple[str, str, str, str]] | None = None

    def handle(self, context: RequestContext) -> HandleOutcome:
        self.calls_seen = list(self.client.calls)
        return HandleOutcome(ok=True)


class TestProcessingMarkBeforeHandler:
    def test_eyes_is_requested_before_the_handler_starts(self, database) -> None:
        handler = CallsAtHandle()
        worker, queue, client = make_worker(database=database, handler=handler)
        handler.client = client
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert handler.calls_seen is not None, "핸들러가 돌지 않았다"
        assert ("add", "C1", "1.1", "eyes") in handler.calls_seen, "핸들러가 돌 때 처리 중 표식 요청이 없다"
