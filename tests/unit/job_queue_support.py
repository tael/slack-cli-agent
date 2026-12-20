"""Job queue double for ingress tests; only enqueue and the thread block lookup do work."""

from __future__ import annotations

from collections.abc import Collection, Sequence

from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.jobs.ports import ChainTail, Job, JobFence, ReclaimResult


class FakeJobQueue:
    """Of the JobQueue contract, only enqueue matters here."""

    def __init__(
        self,
        *,
        enqueue_result: bool = True,
        raise_on_enqueue: bool = False,
        fail_times: int = 0,
        blocked: bool = False,
    ) -> None:
        self.enqueued: list[RequestContext] = []
        self._enqueue_result = enqueue_result
        self._raise_on_enqueue = raise_on_enqueue
        self._fail_times = fail_times
        self._blocked = blocked
        # Without this cap passed through, a request that failed for good never gets retried.
        self.enqueue_limits: list[int] = []

    def enqueue(
        self, ctx: RequestContext, max_attempts: int = 0, *,
        fence: JobFence | None = None, daily_cap: int | None = None,
    ) -> bool:
        if self._fail_times > 0:
            self._fail_times -= 1
            raise RuntimeError("큐 저장소 장애")
        if self._raise_on_enqueue:
            raise RuntimeError("큐 저장소 장애")
        self.enqueued.append(ctx)
        self.enqueue_limits.append(max_attempts)
        return self._enqueue_result

    def has_unfinished(self, channel: str, message_ts: str) -> bool:
        raise NotImplementedError

    def holds_lease(self, fence: JobFence) -> bool:
        raise NotImplementedError

    def running_requester(self, channel: str, thread_ts: str) -> str | None:
        raise NotImplementedError

    def running_job(self, channel: str, thread_ts: str) -> Job | None:
        raise NotImplementedError

    def absorb_queued(
        self, channel: str, message_tss: Sequence[str], *, into_job_id: int | None = None,
    ) -> list[RequestContext]:
        raise NotImplementedError

    def request_stop(self, channel: str, thread_ts: str, requester: str) -> bool:
        raise NotImplementedError

    def stop_requested(self, job_id: int, lease: str) -> bool:
        raise NotImplementedError

    def attach_absorbed(
        self, channel: str, message_ts: str, targets: Sequence[str], *, fence: JobFence | None = None,
    ) -> bool:
        raise NotImplementedError

    def resume_chain_tails(self, since: float) -> list[ChainTail]:
        raise NotImplementedError

    def claim_next(self, worker_id: str) -> Job | None:
        raise NotImplementedError

    def claim_next_representative(
        self, worker_id: str
    ) -> tuple[Job | None, list[RequestContext]]:
        raise NotImplementedError

    def heartbeat(self, job_id: int, lease: str) -> None:
        raise NotImplementedError

    def complete(self, job_id: int, ok: bool, failure: str = "", *, lease: str) -> bool:
        raise NotImplementedError

    def requeue(self, job_id: int, *, lease: str) -> bool:
        raise NotImplementedError

    def reclaim_stale(
        self, deadline: float, max_attempts: int, exclude_ids: Collection[int] = ()
    ) -> ReclaimResult:
        raise NotImplementedError

    def blocked_on_thread(self, thread_ts: str, message_ts: str) -> bool:
        return self._blocked

    def pending(self, limit: int = 50) -> list[Job]:
        raise NotImplementedError

    def counts(self) -> dict[str, int]:
        raise NotImplementedError

    def purge_finished(self, before: float) -> int:
        raise NotImplementedError
