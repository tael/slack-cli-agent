"""Who puts the in-progress mark on a request: ingress when it does not wait, the worker otherwise."""

from __future__ import annotations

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

from slack_cli_agent.slack.reactions import ReactionMarker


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
