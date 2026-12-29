"""SQLite implementation of the job queue. Contract lives in ports.JobQueue."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import replace
from uuid import uuid4

from ..core.context import (
    ABSORBED_FIELD,
    AUTO_RESUME_KEY,
    RequestContext,
    queue_absorbed_targets,
    reaction_target,
    with_queue_absorbed,
)
from ..storage.database import Database
from ..storage.repository import SqliteRepository
from .ports import (
    ABSORBED_FAILURE,
    ChainTail,
    DailyCapReachedError,
    Job,
    JobFence,
    JobStatus,
    LeaseLostError,
    ReclaimResult,
)

log = logging.getLogger(__name__)

DAY_SEC = 86400.0


class SqliteJobQueue(SqliteRepository):
    def __init__(self, db: Database, now: Callable[[], float] = time.time) -> None:
        super().__init__(db)
        self._now = now

    def enqueue(
        self, ctx: RequestContext, max_attempts: int = 0, *,
        fence: JobFence | None = None, daily_cap: int | None = None,
    ) -> bool:
        """Enqueue a job, returning True if it was newly inserted.

        The (channel, message_ts) uniqueness is fine for queued/running/completed
        rows, but a failed row would otherwise keep occupying that key forever,
        silently swallowing re-enqueue attempts for a mention that never got a
        reply. So failed rows get reopened back to queued instead of ignored,
        unless they've already hit max_attempts.
        """
        with self._transaction() as conn:
            if fence is not None and not self._holds(conn, fence):
                raise LeaseLostError(f"점유를 잃은 작업 {fence.job_id}")
            if daily_cap is not None and self._resumes_since(conn, self._now() - DAY_SEC) >= daily_cap:
                raise DailyCapReachedError(f"하루 이어받기 상한 {daily_cap}")
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO jobs
                  (channel, thread_ts, message_ts, user_id, payload,
                   status, created_at, attempts)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (ctx.channel, ctx.thread_ts, ctx.ts, ctx.user,
                 ctx.to_json(), JobStatus.QUEUED.value, self._now()),
            )
            if cursor.rowcount > 0:
                return True
            return self._reopen_failed(conn, ctx, max_attempts)

    @staticmethod
    def _resumes_since(conn: sqlite3.Connection, since: float) -> int:
        row = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE created_at >= ? AND json_extract(payload, ?) IS NOT NULL",
            (since, f"$.extra.{AUTO_RESUME_KEY}"),
        ).fetchone()
        return int(row[0])

    def has_unfinished(self, channel: str, message_ts: str) -> bool:
        return self._fetch_one(
            "SELECT 1 FROM jobs WHERE channel = ? AND message_ts = ? AND status IN (?, ?)",
            (channel, message_ts, JobStatus.QUEUED.value, JobStatus.RUNNING.value),
        ) is not None

    def holds_lease(self, fence: JobFence) -> bool:
        with self._transaction() as conn:
            return self._holds(conn, fence)

    def running_requester(self, channel: str, thread_ts: str) -> str | None:
        row = self._fetch_one(
            "SELECT user_id FROM jobs WHERE channel = ? AND thread_ts = ? AND status = ?",
            (channel, thread_ts, JobStatus.RUNNING.value),
        )
        return None if row is None else str(row["user_id"] or "")

    def running_job(self, channel: str, thread_ts: str) -> Job | None:
        row = self._fetch_one(
            """
            SELECT id, payload, attempts, created_at, lease FROM jobs
             WHERE channel = ? AND thread_ts = ? AND status = ?
            """,
            (channel, thread_ts, JobStatus.RUNNING.value),
        )
        return None if row is None else self._to_job(row, lease=str(row["lease"] or ""))

    def absorb_queued(
        self, channel: str, message_tss: Sequence[str], *, into_job_id: int | None = None,
    ) -> list[RequestContext]:
        """Completes the still-queued jobs of these messages as absorbed and returns their contexts."""
        absorbed: list[RequestContext] = []
        with self._transaction() as conn:
            if into_job_id is not None and not self._is_running(conn, into_job_id):
                # A requeued representative cannot carry the marks, so the
                # messages stay queued and run on their own.
                return absorbed
            for message_ts in dict.fromkeys(message_tss):
                row = conn.execute(
                    "SELECT id, payload FROM jobs WHERE channel = ? AND message_ts = ? AND status = ?",
                    (channel, message_ts, JobStatus.QUEUED.value),
                ).fetchone()
                if row is None:
                    continue
                conn.execute(
                    "UPDATE jobs SET status = ?, finished_at = ?, failure = ? WHERE id = ?",
                    (JobStatus.COMPLETED.value, self._now(), ABSORBED_FAILURE, row["id"]),
                )
                absorbed.append(RequestContext.from_json(row["payload"]))
            if absorbed and into_job_id is not None:
                self._record_absorbed_on(conn, into_job_id, absorbed)
        return absorbed

    @staticmethod
    def _is_running(conn: sqlite3.Connection, job_id: int) -> bool:
        return conn.execute(
            "SELECT 1 FROM jobs WHERE id = ? AND status = ?", (job_id, JobStatus.RUNNING.value),
        ).fetchone() is not None

    def _record_absorbed_on(self, conn: sqlite3.Connection, job_id: int, absorbed: Sequence[RequestContext]) -> None:
        row = conn.execute("SELECT payload FROM jobs WHERE id = ?", (job_id,)).fetchone()
        rep = RequestContext.from_json(row["payload"])
        rep = with_queue_absorbed(rep, self._absorbed_targets(rep, absorbed))
        conn.execute("UPDATE jobs SET payload = ? WHERE id = ?", (rep.to_json(), job_id))

    def request_stop(self, channel: str, thread_ts: str, requester: str) -> bool:
        """The condition carries the dedupe: a second call for the same claim updates nothing."""
        cursor = self._execute(
            """
            UPDATE jobs SET stop_lease = lease
             WHERE channel = ? AND thread_ts = ? AND status = ? AND user_id = ?
               AND lease != '' AND stop_lease != lease
            """,
            (channel, thread_ts, JobStatus.RUNNING.value, requester),
        )
        return cursor.rowcount > 0

    def stop_requested(self, job_id: int, lease: str) -> bool:
        if not lease:
            return False
        return self._fetch_one(
            "SELECT 1 FROM jobs WHERE id = ? AND status = ? AND lease = ? AND stop_lease = lease",
            (job_id, JobStatus.RUNNING.value, lease),
        ) is not None

    @staticmethod
    def _holds(conn: sqlite3.Connection, fence: JobFence) -> bool:
        row = conn.execute(
            "SELECT 1 FROM jobs WHERE id = ? AND status = ? AND lease = ?",
            (fence.job_id, JobStatus.RUNNING.value, fence.lease),
        ).fetchone()
        return row is not None

    def _reopen_failed(self, conn: sqlite3.Connection, ctx: RequestContext, max_attempts: int) -> bool:
        """Reopen a failed row matching this key back to queued. True if reopened.

        Clears the previous failure reason and worker/time fields too, or a
        queued job would still show a stale failure on status queries.
        `attempts` is left alone since it's what max_attempts checks against.
        """
        condition = "status = ? AND channel = ? AND message_ts = ?"
        params: list[object] = [JobStatus.FAILED.value, ctx.channel, ctx.ts]
        if max_attempts > 0:
            condition += " AND attempts < ?"
            params.append(max_attempts)
        cursor = conn.execute(
            f"""
            UPDATE jobs
               SET status = ?, payload = ?, worker_id = NULL, started_at = NULL,
                   heartbeat_ts = NULL, finished_at = NULL, failure = NULL
             WHERE {condition}
            """,
            [JobStatus.QUEUED.value, ctx.to_json(), *params],
        )
        return cursor.rowcount > 0

    def claim_next(self, worker_id: str) -> Job | None:
        now = self._now()
        with self._transaction() as conn:
            row = conn.execute(
                """
                SELECT id, payload, attempts, created_at FROM jobs
                 WHERE status = ?
                   AND thread_ts NOT IN (
                       SELECT thread_ts FROM jobs WHERE status = ?
                   )
                 ORDER BY created_at, id
                 LIMIT 1
                """,
                (JobStatus.QUEUED.value, JobStatus.RUNNING.value),
            ).fetchone()
            if row is None:
                return None
            lease = uuid4().hex
            conn.execute(
                """
                UPDATE jobs
                   SET status = ?, worker_id = ?, started_at = ?,
                       heartbeat_ts = ?, attempts = attempts + 1, lease = ?
                 WHERE id = ?
                """,
                (JobStatus.RUNNING.value, worker_id, now, now, lease, row["id"]),
            )
        return self._to_job(row, attempts_delta=1, lease=lease)

    def claim_next_representative(
        self, worker_id: str
    ) -> tuple[Job | None, list[RequestContext]]:
        """Claim the newest queued job on the next eligible thread, burying the
        older same-thread queued requests behind it.

        The persistent queue serializes a thread and runs every backlogged
        request one at a time, posting a reply for each. That repeats the
        catch-up sweep's problem: when several requests pile up on one thread
        while it is busy, only the newest needs an answer — its reply restores
        the whole thread context — and the rest are the same request restated.
        The newest becomes the representative and the older ones are collapsed
        to COMPLETED and returned so the caller marks them like the
        representative instead of answering each.

        Thread selection matches `claim_next`: the thread whose oldest queued
        job has waited longest and which has nothing running, so cross-thread
        fairness is unchanged — only within-thread backlog is collapsed.

        A job carrying files is never buried: the representative reads only its
        own attachments, so the files would be marked done unread. It stays
        queued and runs on a later claim.
        """
        now = self._now()
        with self._transaction() as conn:
            head = conn.execute(
                """
                SELECT thread_ts FROM jobs
                 WHERE status = ?
                   AND thread_ts NOT IN (
                       SELECT thread_ts FROM jobs WHERE status = ?
                   )
                 ORDER BY created_at, id
                 LIMIT 1
                """,
                (JobStatus.QUEUED.value, JobStatus.RUNNING.value),
            ).fetchone()
            if head is None:
                return None, []
            rows = conn.execute(
                """
                SELECT id, payload, attempts, created_at FROM jobs
                 WHERE status = ? AND thread_ts = ?
                 ORDER BY created_at, id
                """,
                (JobStatus.QUEUED.value, head["thread_ts"]),
            ).fetchall()
            rep_row = rows[-1]
            lease = uuid4().hex
            conn.execute(
                """
                UPDATE jobs
                   SET status = ?, worker_id = ?, started_at = ?,
                       heartbeat_ts = ?, attempts = attempts + 1, lease = ?
                 WHERE id = ?
                """,
                (JobStatus.RUNNING.value, worker_id, now, now, lease, rep_row["id"]),
            )
            buried: list[RequestContext] = []
            for row in rows[:-1]:
                if RequestContext.from_json(row["payload"]).files:
                    continue
                conn.execute(
                    "UPDATE jobs SET status = ?, finished_at = ?, failure = ? WHERE id = ?",
                    (JobStatus.COMPLETED.value, now, ABSORBED_FAILURE, row["id"]),
                )
                buried.append(RequestContext.from_json(row["payload"]))
            rep = RequestContext.from_json(rep_row["payload"])
            if buried:
                rep = with_queue_absorbed(rep, self._absorbed_targets(rep, buried))
                conn.execute("UPDATE jobs SET payload = ? WHERE id = ?", (rep.to_json(), rep_row["id"]))
        job = self._to_job(rep_row, attempts_delta=1, lease=lease)
        return replace(job, context=rep), buried

    @staticmethod
    def _absorbed_targets(rep: RequestContext, buried: Sequence[RequestContext]) -> list[str]:
        found: list[str] = []
        for message in buried:
            found.append(reaction_target(message))
            step = (message.extra or {}).get(AUTO_RESUME_KEY) or {}
            found.extend(str(ts) for ts in step.get(ABSORBED_FIELD) or [])
            found.extend(queue_absorbed_targets(message))
        own = reaction_target(rep)
        return [ts for ts in dict.fromkeys(found) if ts != own]

    def heartbeat(self, job_id: int, lease: str) -> None:
        self._execute(
            "UPDATE jobs SET heartbeat_ts = ? WHERE id = ? AND status = ? AND lease = ?",
            (self._now(), job_id, JobStatus.RUNNING.value, lease),
        )

    def complete(self, job_id: int, ok: bool, failure: str = "", *, lease: str) -> bool:
        """`lease` fences the write against a worker that came back late.

        A reclaimed job is claimed again under a new lease. Without the fence,
        the old worker's result overwrites the claim that is actually running,
        and the thread stops being serialized.
        """
        status = JobStatus.COMPLETED if ok else JobStatus.FAILED
        cursor = self._execute(
            "UPDATE jobs SET status = ?, finished_at = ?, failure = ?"
            " WHERE id = ? AND status = ? AND lease = ?",
            (status.value, self._now(), failure, job_id, JobStatus.RUNNING.value, lease),
        )
        if cursor.rowcount == 0:
            log.warning(
                "이 점유의 결과가 아니라 기록하지 않았다 : 작업 %d, 점유 %s", job_id, lease
            )
            return False
        return True

    def requeue(self, job_id: int, *, lease: str) -> bool:
        """Puts a job back in the queue. Fenced the same way complete() is:
        a worker shutting down must not requeue the attempt that replaced it,
        which would let a third worker claim the same request.
        """
        cursor = self._execute(
            """
            UPDATE jobs SET status = ?, worker_id = NULL,
                   started_at = NULL, heartbeat_ts = NULL, lease = ''
             WHERE id = ? AND status = ? AND lease = ?
            """,
            (JobStatus.QUEUED.value, job_id, JobStatus.RUNNING.value, lease),
        )
        if cursor.rowcount == 0:
            log.warning("이 점유가 아니라 되돌리지 않았다 : 작업 %d, 점유 %s", job_id, lease)
            return False
        return True

    def reclaim_stale(
        self,
        deadline: float,
        max_attempts: int,
        exclude_ids: Collection[int] = (),
    ) -> ReclaimResult:
        requeued: list[RequestContext] = []
        failed: list[RequestContext] = []
        skip = tuple(exclude_ids)
        condition = "status = ? AND (heartbeat_ts IS NULL OR heartbeat_ts < ?)"
        params: list[object] = [JobStatus.RUNNING.value, deadline]
        if skip:
            condition += f" AND id NOT IN ({','.join('?' * len(skip))})"
            params.extend(skip)

        with self._transaction() as conn:
            rows = conn.execute(
                f"SELECT id, payload, attempts FROM jobs WHERE {condition}",
                params,
            ).fetchall()

            for row in rows:
                context = RequestContext.from_json(row["payload"])
                if int(row["attempts"]) >= max_attempts:
                    conn.execute(
                        "UPDATE jobs SET status = ?, finished_at = ?, failure = ?"
                        " WHERE id = ?",
                        (JobStatus.FAILED.value, self._now(),
                         "워커 응답 없음. 재시도 상한 초과", row["id"]),
                    )
                    failed.append(context)
                else:
                    conn.execute(
                        """
                        UPDATE jobs SET status = ?, worker_id = NULL,
                               started_at = NULL, heartbeat_ts = NULL
                         WHERE id = ?
                        """,
                        (JobStatus.QUEUED.value, row["id"]),
                    )
                    requeued.append(context)

        return ReclaimResult(requeued=requeued, failed=failed)

    def attach_absorbed(
        self, channel: str, message_ts: str, targets: Sequence[str], *, fence: JobFence | None = None,
    ) -> bool:
        """Adds reaction targets to the absorbed list of a queued resume step."""
        with self._transaction() as conn:
            if fence is not None and not self._holds(conn, fence):
                raise LeaseLostError(f"점유를 잃은 작업 {fence.job_id}")
            row = conn.execute(
                "SELECT id, payload FROM jobs WHERE channel = ? AND message_ts = ? AND status = ?",
                (channel, message_ts, JobStatus.QUEUED.value),
            ).fetchone()
            if row is None:
                return False
            context = RequestContext.from_json(row["payload"])
            step = dict((context.extra or {}).get(AUTO_RESUME_KEY) or {})
            if not step:
                return False
            merged = list(dict.fromkeys([*(step.get(ABSORBED_FIELD) or []), *targets]))
            step[ABSORBED_FIELD] = merged
            updated = replace(context, extra={**context.extra, AUTO_RESUME_KEY: step})
            conn.execute("UPDATE jobs SET payload = ? WHERE id = ?", (updated.to_json(), row["id"]))
        return True

    def resume_chain_tails(self, since: float) -> list[ChainTail]:
        rows = self._fetch_all(
            "SELECT payload, status, failure FROM jobs WHERE created_at >= ? AND payload LIKE ? ORDER BY id",
            (since, f'%"{AUTO_RESUME_KEY}"%'),
        )
        steps: dict[tuple[str, str], list[tuple[int, RequestContext, str, str]]] = {}
        for row in rows:
            context = RequestContext.from_json(row["payload"])
            step = (context.extra or {}).get(AUTO_RESUME_KEY)
            if not step or not step.get("origin_ts"):
                continue
            origin = (context.channel, str(step["origin_ts"]))
            steps.setdefault(origin, []).append((int(step.get("n") or 0), context, row["status"], row["failure"] or ""))
        tails: list[ChainTail] = []
        finished = (JobStatus.COMPLETED.value, JobStatus.FAILED.value)
        for chain in steps.values():
            _, context, status, failure = max(chain, key=lambda item: item[0])
            if failure == ABSORBED_FAILURE:
                continue
            if all(item[2] in finished for item in chain):
                tails.append(ChainTail(context, status == JobStatus.COMPLETED.value and not failure))
        return tails

    def blocked_on_thread(self, thread_ts: str, message_ts: str) -> bool:
        """True if another unfinished job on this thread_ts would be claimed first.

        Scoped by thread_ts alone, matching claim_next — scoping it by channel
        too would report "free to start" for a job that claim_next still blocks.
        """
        row = self._fetch_one(
            """
            SELECT 1 FROM jobs
             WHERE thread_ts = ? AND message_ts != ? AND status IN (?, ?)
             LIMIT 1
            """,
            (thread_ts, message_ts, JobStatus.QUEUED.value, JobStatus.RUNNING.value),
        )
        return row is not None

    def pending(self, limit: int = 50) -> list[Job]:
        rows = self._fetch_all(
            """
            SELECT id, payload, attempts, created_at FROM jobs
             WHERE status = ? ORDER BY created_at, id LIMIT ?
            """,
            (JobStatus.QUEUED.value, limit),
        )
        return [self._to_job(row) for row in rows]

    def counts(self) -> dict[str, int]:
        rows = self._fetch_all("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")
        return {row["status"]: int(row["n"]) for row in rows}

    def purge_finished(self, before: float) -> int:
        cursor = self._execute(
            "DELETE FROM jobs WHERE status IN (?, ?) AND finished_at < ?",
            (JobStatus.COMPLETED.value, JobStatus.FAILED.value, before),
        )
        return cursor.rowcount

    @staticmethod
    def _to_job(row: sqlite3.Row, attempts_delta: int = 0, lease: str = "") -> Job:
        return Job(
            id=int(row["id"]),
            context=RequestContext.from_json(row["payload"]),
            attempts=int(row["attempts"]) + attempts_delta,
            created_at=float(row["created_at"]),
            lease=lease,
        )
