"""Job queue contract. Callers depend only on this Protocol, not on any
particular implementation. Verified by tests/unit/test_jobs.py.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from ..core.context import RequestContext


class JobStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class Job:
    id: int
    context: RequestContext
    attempts: int
    created_at: float
    #: Unique per claim. Empty for a job that is not currently claimed.
    lease: str = ""


@dataclass(frozen=True)
class JobFence:
    """The claim an enqueue must still hold: the source job is RUNNING under this lease."""

    job_id: int
    lease: str


class LeaseLostError(Exception):
    """The fenced claim no longer holds, so nothing was enqueued."""


class DailyCapReachedError(Exception):
    """The resume jobs created within a day already reach the cap, so nothing was enqueued."""


ABSORBED_FAILURE = "대표 요청에 흡수됨"


@dataclass(frozen=True)
class ChainTail:
    """The finished last step of an auto-resume chain, and whether it ended well."""

    context: RequestContext
    ok: bool


@dataclass(frozen=True)
class ReclaimResult:
    """Outcome of reclaiming stale jobs; callers use it to undo reaction marks."""

    requeued: list[RequestContext]
    failed: list[RequestContext]

    @property
    def total(self) -> int:
        return len(self.requeued) + len(self.failed)


@runtime_checkable
class StaleJobReclaimer(Protocol):
    """The one method WorkerHeartbeat needs. JobQueue satisfies it.

    Declared separately so the heartbeat isn't typed against the whole queue
    surface it never touches.
    """

    def reclaim_stale(
        self,
        deadline: float,
        max_attempts: int,
        exclude_ids: Collection[int] = (),
    ) -> ReclaimResult: ...


@runtime_checkable
class JobQueue(Protocol):
    def enqueue(
        self, ctx: RequestContext, max_attempts: int = 0, *,
        fence: JobFence | None = None, daily_cap: int | None = None,
    ) -> bool:
        """True if newly inserted, False if this channel/message already has a job.

        A previously failed job for the same key is the exception: it gets
        reopened to queued and returns True, so a retried mention isn't
        silently dropped. `max_attempts`, when positive, caps how many failed
        attempts get reopened this way. With `fence`, raises LeaseLostError
        instead of enqueuing when that claim no longer holds. With `daily_cap`,
        raises DailyCapReachedError when that many auto-resume jobs were already
        created in the last day; the count and the insert share one transaction.
        """

    def has_unfinished(self, channel: str, message_ts: str) -> bool:
        """True if a queued or running job exists for this message."""

    def holds_lease(self, fence: JobFence) -> bool:
        """True while the running job still belongs to the claim in `fence`."""

    def running_requester(self, channel: str, thread_ts: str) -> str | None:
        """The requester of the job running on this thread, or None when none is running."""

    def running_job(self, channel: str, thread_ts: str) -> Job | None:
        """The job running on this thread with its current lease, or None when none is running."""

    def absorb_queued(
        self, channel: str, message_tss: Sequence[str], *, into_job_id: int | None = None,
    ) -> list[RequestContext]:
        """Completes the queued jobs of these messages as absorbed into the running turn.

        With `into_job_id`, the absorbed reaction targets are also stored on that running job's
        payload, so a requeue or a retry of it still settles them.

        Returns the contexts of the rows it changed; a message with no queued
        row (already claimed or finished) is skipped.
        """

    def request_stop(self, channel: str, thread_ts: str, requester: str) -> bool:
        """Marks the running job of this thread, started by `requester`, as stopped by the user.

        True only when the mark is new; a repeat for the same claim, a queued
        job and a finished one all return False.
        """

    def stop_requested(self, job_id: int, lease: str) -> bool:
        """True while the claim `lease` of this running job carries a user stop."""

    def claim_next(self, worker_id: str) -> Job | None:
        """Claim the oldest queued job on a thread with no job running.

        Contract:
        - never two jobs running on the same thread_ts at once
        - never hands the same job to two concurrent workers
        - claimed job becomes RUNNING with attempts incremented by 1
        - None if nothing is queued
        """

    def claim_next_representative(
        self, worker_id: str
    ) -> tuple[Job | None, list[RequestContext]]:
        """Like `claim_next`, but collapses a thread's queued backlog.

        Claims the newest queued job on the next eligible thread as the
        representative and returns the older same-thread queued requests,
        already resolved in the queue, so the caller can mark them like the
        representative rather than answering each one. Same thread-selection
        and serialization as `claim_next`; only within-thread backlog differs.
        """

    def heartbeat(self, job_id: int, lease: str) -> None:
        """Mark the job as still alive. Stale heartbeats get reclaimed."""

    def complete(self, job_id: int, ok: bool, failure: str = "", *, lease: str) -> bool:
        """Finish the job, unblocking the next one queued on its thread."""

    def requeue(self, job_id: int, *, lease: str) -> bool:
        """Cancel a running job back to queued, e.g. on shutdown."""

    def attach_absorbed(
        self, channel: str, message_ts: str, targets: Sequence[str], *, fence: JobFence | None = None,
    ) -> bool:
        """Adds reaction targets to the absorbed list of a queued resume step.

        False when no queued row has that key. With a fence, raises LeaseLostError if
        the caller no longer holds the job, in the same transaction as the write.
        """

    def resume_chain_tails(self, since: float) -> list[ChainTail]:
        """Finished last steps of auto-resume chains created after `since`.

        A chain with any step still queued or running has no tail.
        """

    def reclaim_stale(
        self,
        deadline: float,
        max_attempts: int,
        exclude_ids: Collection[int] = (),
    ) -> ReclaimResult:
        """Handle running jobs whose heartbeat is older than `deadline`.

        Requeues if under max_attempts, otherwise marks failed. The lookup and
        the state transition must happen in one transaction.

        `exclude_ids` are jobs the caller is handling right now, which must be
        left alone however old their heartbeat looks.
        """

    def blocked_on_thread(self, thread_ts: str, message_ts: str) -> bool:
        """Whether another unfinished job would run before this one.

        Mirrors `claim_next`'s serialization: a job can't be claimed while
        any other QUEUED or RUNNING job shares its thread_ts. Callers use
        this to tell "waiting on an earlier request" apart from "about to
        start", which are otherwise indistinguishable at enqueue time.
        """

    def pending(self, limit: int = 50) -> list[Job]:
        """Queued jobs, oldest first."""

    def counts(self) -> dict[str, int]:
        """Job count per status."""

    def purge_finished(self, before: float) -> int:
        """Delete old finished jobs, returning how many were removed."""
