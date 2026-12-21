"""Who puts the in-progress mark on a request: ingress when it does not wait, the worker otherwise."""

from __future__ import annotations

from typing import Any

from job_queue_support import FakeJobQueue
from test_ingress import (  # noqa: F401
    FakeWebClient,
    admin_router,
    gate,
    listener,
    make_ingress,
    mention_event,
    registry,
)
from test_worker import ctx, make_worker

from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.ports import HandleOutcome
from slack_cli_agent.slack.reactions import ReactionMarker


class CallsAtHandle:
    def __init__(self) -> None:
        self.client: Any = None
        self.calls_seen: list[tuple[str, str, str, str]] | None = None

    def handle(self, context: RequestContext) -> HandleOutcome:
        self.calls_seen = list(self.client.calls)
        return HandleOutcome(ok=True)


class TestIngressStamp:
    def test_request_marked_processing_is_stamped_with_the_first_reaction_time(
        self, listener, admin_router, tmp_path  # noqa: F811
    ) -> None:
        """The worker skips its own marks only for a request that carries this stamp."""
        queue = FakeJobQueue(blocked=False)
        ingress = make_ingress(
            listener=listener, queue=queue, reactions=ReactionMarker(FakeWebClient()),
            admin_router=admin_router, tmp_path=tmp_path,
        )

        ingress.handle_app_mention(mention_event())

        assert queue.enqueued[0].first_reaction_at is not None

    def test_waiting_request_carries_no_stamp_so_the_worker_marks_it_when_it_starts(
        self, listener, admin_router, tmp_path  # noqa: F811
    ) -> None:
        queue = FakeJobQueue(blocked=True)
        ingress = make_ingress(
            listener=listener, queue=queue, reactions=ReactionMarker(FakeWebClient()),
            admin_router=admin_router, tmp_path=tmp_path,
        )

        ingress.handle_app_mention(mention_event())

        assert queue.enqueued[0].first_reaction_at is None


class TestWorkerMarks:
    def test_ingress_marked_job_gets_no_second_round_of_marks_from_the_worker(self, database) -> None:
        """Clearing hourglass and adding eyes again is two Slack calls in front of the handler on every turn."""
        worker, queue, client = make_worker(database=database, now=lambda: 2000.0)
        queue.enqueue(ctx("1.1").with_first_reaction(1500.0))

        worker.run_once()

        assert ("add", "C1", "1.1", "eyes") not in client.calls
        assert client.calls.count(("remove", "C1", "1.1", "hourglass")) == 1
        assert ("add", "C1", "1.1", "white_check_mark") in client.calls

    def test_requeued_job_marks_again_even_with_an_ingress_stamp(self, database) -> None:
        """A requeue puts hourglass back, so the second claim has to restore eyes."""
        worker, queue, client = make_worker(database=database, now=lambda: 2000.0)
        queue.enqueue(ctx("1.1").with_first_reaction(1500.0))
        first = queue.claim_next("other")
        assert first is not None
        assert queue.requeue(first.id, lease=first.lease)

        worker.run_once()

        assert ("remove", "C1", "1.1", "hourglass") in client.calls
        assert ("add", "C1", "1.1", "eyes") in client.calls

    def test_eyes_is_requested_before_the_handler_starts(self, database) -> None:
        """The pipeline never requests eyes, so the worker has to before handing the job over."""
        handler = CallsAtHandle()
        worker, queue, client = make_worker(database=database, handler=handler)
        handler.client = client
        queue.enqueue(ctx("1.1"))

        worker.run_once()

        assert handler.calls_seen is not None, "핸들러가 돌지 않았다"
        assert ("add", "C1", "1.1", "eyes") in handler.calls_seen, "핸들러가 돌 때 처리 중 표식 요청이 없다"
