"""Consumes the job queue. Request handling itself is injected via the
`RequestHandler` protocol, not this class's job.

`JobQueue.enqueue`'s uniqueness constraint on (channel, message_ts) only blocks
duplicates that are still pending — not ones currently running or already
finished-and-purged. `_enqueue_new` closes that gap by also checking in-memory
running/pending state before a catch-up sweep re-adds something.
"""

from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from ..admin.admission import AdminAdmission, ClaimUnavailable
from ..config.settings import RuntimeSettings
from ..core.context import RequestContext, queue_absorbed_targets
from ..core.lifecycle import InflightCounter, InflightRegistry
from ..core.ports import HandleOutcome, RequestHandler
from ..engine.claude_interactive.exit_handoff import drain_pending_exits
from ..engine.claude_interactive.pty_driver import terminate_live_interactive
from ..engine.stream_json import terminate_live_stream_json
from ..engine.turn_cancel import TurnCancel, holding_cancel
from ..guard import steering
from ..jobs.claim import holding_claim
from ..jobs.heartbeat import WorkerHeartbeat
from ..jobs.ports import Job, JobFence, JobQueue, LeaseLostError, ReclaimResult
from ..reliability.catchup import CatchupReport, RetryStatus
from ..reliability.ports import CatchupPort
from ..reliability.restart import APPLY_HOLD_MAX_SEC, APPLY_REQUESTER_GRACE_SEC, ApplyRequest
from ..reliability.watchjobs import ActiveWatchPort
from ..slack.reactions import USER_STOPPED_REASON, ReactionMarker
from .auto_resume import absorbed_targets, next_step_ts, reaction_ts
from .slots import ConcurrencySlots, SlotToken, ThreadSlots
from .wake import IdleWake

_REAL_SLEEP = time.sleep

_Mark = Callable[[str, str], None]

ORPHAN_MARK_WINDOW_SEC = 6 * 3600.0
#: How often a running turn looks for a user stop; the heartbeat keeps its own interval.
STOP_POLL_SEC = 1.0
ORPHAN_MARK_MAX_LOOKUPS = 50
ATTACH_ABSORBED_ATTEMPTS = 2
ORPHAN_MARK_MAX_ATTEMPTS = 3
IN_PROGRESS_MARKS = frozenset({"eyes", "hourglass"})

log = logging.getLogger(__name__)


class Worker:
    def __init__(
        self,
        *,
        queue: JobQueue,
        handler: RequestHandler,
        heartbeat: WorkerHeartbeat,
        catchup: CatchupPort,
        markers: ReactionMarker,
        settings: RuntimeSettings,
        worker_id: str = "worker",
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        inflight: InflightCounter | None = None,
        # Records each handling request's identity and start time so the state snapshot
        # can list what is in flight. None keeps a standalone Worker working — it just
        # has nothing to list.
        active: InflightRegistry | None = None,
        # reclaim picks the mark from this: a watched message put back in the queue
        # would otherwise read as waiting while its watch runs.
        watch_jobs: ActiveWatchPort | None = None,
        # None keeps the old behavior: everything recovered goes to the model.
        # A missing injection must not make a recovered request disappear.
        admin: AdminAdmission | None = None,
        # Shared with the ingress reviews so the two together stay under max_concurrent.
        # None keeps the cap inside this process.
        slots: ConcurrencySlots | None = None,
    ) -> None:
        self._queue = queue
        self._slots = slots
        self._handler = handler
        self._heartbeat = heartbeat
        self._catchup = catchup
        self._markers = markers
        self._watch_jobs = watch_jobs
        self._orphans_checked = False
        self._orphan_attempts = 0
        self._orphans_running = False
        self._admin = admin
        self._settings = settings
        self._worker_id = worker_id
        self._now = now
        self._sleep = sleep
        # Real time waits on the stop event so the join after a job returns at
        # once instead of after a full interval; an injected sleep stays in control.
        self._heartbeat_wait: Callable[[threading.Event, float], object] = (
            threading.Event.wait if sleep is _REAL_SLEEP
            else lambda _stop, interval: sleep(interval)
        )
        # Shutdown checks this; without an injected one, a standalone Worker still
        # needs its own so shutdown knows whether to wait.
        self._inflight = inflight or InflightCounter()
        self._active = active or InflightRegistry()
        # Reentrant: the TERM handler runs on the main thread and reads the
        # running set through restart_requester_discount. The main thread also
        # takes this lock in its claim loop (holding_claims, _enqueue_new), so
        # a signal landing inside that section would wait on its own thread's
        # lock until SIGKILL with a plain Lock.
        self._lock = threading.RLock()
        self._wake: IdleWake | None = None
        self._notify_completed: Callable[[], None] | None = None
        self._running: dict[int, Job] = {}
        # Catch-up-representative key -> the requests it absorbed, so the same
        # reaction mark gets applied to them once the representative finishes.
        self._skip_groups: dict[tuple[str, str], list[RequestContext]] = {}
        # None keeps the old behavior: no apply request is ever seen.
        self._restart_request: Callable[[], ApplyRequest | None] | None = None
        # The last request seen. The supervisor removes the marker right after
        # its kickstart, while this process may still be in its TERM grace.
        self._seen_request: ApplyRequest | None = None
        self._requester_grace_sec = APPLY_REQUESTER_GRACE_SEC
        self._hold_max_sec = APPLY_HOLD_MAX_SEC
        self._requester_ok: Callable[[RequestContext], bool] | None = None
        self._hold_since: float | None = None
        self._hold_abandoned: float | None = None
        self._on_abandoned: Callable[[ApplyRequest], None] | None = None
        # Wall-clock start per running job: only a turn already running when
        # the marker was written can be the one that wrote it.
        self._started_at: dict[int, float] = {}
        self._steer_dir: Path | None = None

    def attach_steering(self, steer_dir: Path | None) -> None:
        """Seals each job's steering inbox when its engine ends and settles the messages it consumed."""
        self._steer_dir = steer_dir

    def listen_for_wake(self, wake: IdleWake, notify: Callable[[], None] | None = None) -> None:
        """Idle waits end early on a notice; the poll interval stays the fallback. `notify`
        sends one after each recorded completion, since a request queued behind the finished
        one in its thread becomes claimable only then."""
        self._wake = wake
        self._notify_completed = notify

    def _idle(self) -> None:
        interval = self._settings.queue_idle_sleep_sec
        if self._wake is None:
            self._sleep(interval)
        else:
            self._wake.wait(interval)

    def watch_restart_requests(
        self,
        pending: Callable[[], ApplyRequest | None],
        *,
        requester_grace_sec: float = APPLY_REQUESTER_GRACE_SEC,
        hold_max_sec: float = APPLY_HOLD_MAX_SEC,
        requester_ok: Callable[[RequestContext], bool] | None = None,
        on_abandoned: Callable[[ApplyRequest], None] | None = None,
    ) -> None:
        """Polled before every claim. While a request is pending the worker
        claims nothing new and waits for the supervisor's TERM; it does not
        exit by itself, or the supervisor's kickstart restarts it a second
        time. `requester_ok` says whose turn may be the requester the marker
        names. `on_abandoned` is called once for a request the worker stops
        holding for because nobody picked it up."""
        self._on_abandoned = on_abandoned
        self._restart_request = pending
        self._requester_grace_sec = requester_grace_sec
        self._hold_max_sec = hold_max_sec
        self._requester_ok = requester_ok

    def _observe_request(self) -> ApplyRequest | None:
        request = self._restart_request() if self._restart_request is not None else None
        if request is not None:
            self._seen_request = request
        return request

    def holding_claims(self) -> bool:
        """True while an apply request waits for the supervisor. Released when
        the marker goes away, or after hold_max_sec if nobody picks it up
        (no supervisor running): holding forever would stop all replies."""
        request = self._observe_request()
        with self._lock:
            if request is None:
                self._hold_since = None
                return False
            if self._hold_abandoned == request.requested_at:
                return False
            now = time.monotonic()
            if self._hold_since is None:
                self._hold_since = now
                log.warning("재기동 요청이 있어 새 작업을 집지 않는다 : %s", request.turn_id)
            if now - self._hold_since < self._hold_max_sec:
                return True
            self._hold_since = None
            self._hold_abandoned = request.requested_at
        log.warning("재기동 요청을 %.0f초 동안 아무도 집지 않아 작업을 다시 집는다", self._hold_max_sec)
        if self._on_abandoned is not None:
            try:
                self._on_abandoned(request)
            except Exception:
                log.exception("재기동 요청 포기 알림 실패")
        return False

    def _requester_job(self) -> Job | None:
        """The running job whose turn wrote the apply request, if any. The
        marker's turn id is only trusted for a job that was already running
        when it was written and that requester_ok accepts; anything else
        would let one turn mark another person's request finished."""
        request = self._observe_request() or self._seen_request
        key = request.requester() if request is not None else None
        if request is None or key is None:
            return None
        with self._lock:
            for job in self._running.values():
                if job.context.key != key:
                    continue
                started = self._started_at.get(job.id)
                if started is None or math.floor(started) > request.requested_at:
                    return None
                if self._requester_ok is not None and not self._requester_ok(job.context):
                    return None
                return job
        return None

    def restart_requester_discount(self, waited: float) -> int:
        """How many in-flight requests shutdown stops waiting for after
        `waited` seconds: the requesting turn, once its grace is over. Waiting
        on it longer is the deadlock the marker exists to avoid."""
        if waited < self._requester_grace_sec:
            return 0
        return 1 if self._requester_job() is not None else 0

    @property
    def worker_id(self) -> str:
        # Also used as the catch-up epoch lease owner, so it must differ per process.
        return self._worker_id

    @property
    def inflight(self) -> InflightCounter:
        return self._inflight

    @property
    def active(self) -> InflightRegistry:
        return self._active

    def run_once(self) -> bool:
        job, buried = self._queue.claim_next_representative(self._worker_id)
        if job is None:
            return False
        self._bury_behind(job, buried)
        self._process(job)
        return True

    def _bury_behind(self, job: Job, buried: list[RequestContext]) -> None:
        """Tracks the requests collapsed behind this representative so they get
        the same reaction mark once it finishes, the same path a catch-up
        representative's buried messages take."""
        if not buried:
            return
        with self._lock:
            self._skip_groups.setdefault(job.context.key, []).extend(buried)

    def _process(self, job: Job) -> None:
        context = job.context.with_claim(job.created_at, self._now())
        with self._lock:
            self._running[job.id] = job
            self._started_at[job.id] = time.time()
        # A first-claim job that carries the ingress stamp already has eyes. Every other
        # route (waiting, requeued, catch-up, auto-resume, watch) marks here, and an
        # earlier stamp is kept so a requeue does not push the first reaction later.
        if context.first_reaction_at is None or job.attempts > 1:
            self._markers.clear_waiting(context.channel, reaction_ts(context))
            self._markers.mark_processing(context.channel, reaction_ts(context))
            if context.first_reaction_at is None:
                context = context.with_first_reaction(self._now())

        stop_event = threading.Event()
        cancel = TurnCancel()
        beat = threading.Thread(
            target=self._heartbeat_loop, args=(job.id, job.lease, stop_event, cancel), daemon=True
        )
        beat.start()
        try:
            # Only the actual handling counts as in-flight — claiming and
            # recording completion are quick, and it's the handling that shutdown
            # needs to wait for.
            with self._inflight.work(), self._active.track(
                context.channel, context.ts, self._now()
            ), holding_claim(job), holding_cancel(cancel):
                outcome = self._safe_handle(context)
        finally:
            stop_event.set()
            beat.join()
            self._settle_steering(job)

        with self._lock:
            still_running = self._running.pop(job.id, None) is not None
            self._started_at.pop(job.id, None)
        if not still_running:
            # shutdown() already requeued this job; don't finish it a second time.
            return

        self._finish(job, context, outcome)

    def _settle_steering(self, job: Job) -> None:
        """Closes the inbox so nothing is injected after the engine ended, then completes the
        queued jobs whose messages the turn already read. The rest stay queued for the next turn."""
        if self._steer_dir is None:
            return
        try:
            steering.prune(self._steer_dir, self._now())
            consumed = steering.seal(steering.inbox_file(self._steer_dir, job.id))
            absorbed = (
                self._queue.absorb_queued(job.context.channel, consumed, into_job_id=job.id) if consumed else []
            )
        except (OSError, sqlite3.Error, ValueError):
            log.warning("진행 중 전달 메시지를 정리하지 못했다 : 작업 %d", job.id, exc_info=True)
            return
        self._bury_behind(job, absorbed)

    def run_forever(self, should_stop: Callable[[], bool]) -> None:
        # Sleeps on an empty queue so this doesn't busy-poll SQLite; checks should_stop
        # before claiming so a job doesn't get claimed right as shutdown begins and
        # then sit stuck until the stale-job timeout.
        # Claiming stays on this one loop; only the handling goes to a thread. The
        # queue already refuses two jobs on the same thread_ts, so different threads
        # are free to run at once -- what serialized them was this process handling
        # one at a time. max_concurrent is that cap.
        size = max(1, int(self._settings.max_concurrent))
        # The first owner turn after a restart would otherwise pay the cold index walk.
        getattr(self._handler, "warm_retrieval", lambda: None)()
        getattr(self._handler, "open_greeting", lambda: None)()
        if size == 1 and self._slots is None:
            while not should_stop():
                if self.holding_claims() or not self.run_once():
                    self._idle()
            return

        free = self._slots if self._slots is not None else ThreadSlots(size)
        running: list[tuple[threading.Thread, Job]] = []
        while not should_stop():
            # One should_stop call per turn, same as the single-slot loop: the
            # caller's flag is also what the tests step through. The wait is
            # bounded so a pool held by reviews still lets shutdown through.
            if self.holding_claims():
                self._idle()
                continue
            token = free.acquire(timeout=self._settings.queue_idle_sleep_sec)
            if token is None:
                continue
            # A request can arrive while every slot was busy; the slot that
            # just freed must not take new work past it.
            if self.holding_claims():
                free.release(token)
                self._idle()
                continue
            job, buried = self._queue.claim_next_representative(self._worker_id)
            if job is None:
                free.release(token)
                self._idle()
                continue
            self._bury_behind(job, buried)
            thread = threading.Thread(
                target=self._process_and_release, args=(job, free, token), daemon=True
            )
            thread.start()
            running.append((thread, job))
            running = [(t, j) for t, j in running if t.is_alive()]
        # A job left mid-handling would keep its processing mark and be finished
        # by nobody, so the loop does not return before its threads are done --
        # except the turn that asked for a restart, which gets its grace only
        # and is then left to shutdown() to keep out of the queue.
        requester = self._requester_job()
        for thread, job in running:
            if requester is not None and job.id == requester.id:
                thread.join(self._requester_grace_sec)
            else:
                thread.join()

    def _process_and_release(
        self, job: Job, free: ConcurrencySlots, token: SlotToken
    ) -> None:
        try:
            self._process(job)
        finally:
            free.release(token)

    def _safe_handle(self, context: RequestContext) -> HandleOutcome:
        # RequestHandler is contracted not to raise, but if it does anyway, only this
        # job should fail — not take down the whole worker thread.
        try:
            return self._handler.handle(context)
        except Exception as exc:
            log.exception("처리기 예외로 작업 실패: channel=%s ts=%s", context.channel, context.ts)
            return HandleOutcome(ok=False, failure=str(exc))

    def _heartbeat_loop(
        self, job_id: int, lease: str, stop_event: threading.Event, cancel: TurnCancel,
    ) -> None:
        """Beats at the heartbeat interval and, in shorter slices, looks for a user stop of this claim."""
        interval = self._settings.heartbeat_interval_sec
        slice_sec = min(interval, STOP_POLL_SEC)
        since_beat = 0.0
        while not stop_event.is_set():
            self._heartbeat_wait(stop_event, slice_sec)
            if stop_event.is_set():
                break
            since_beat += slice_sec
            if since_beat >= interval:
                since_beat = 0.0
                self._beat(job_id, lease)
            if not cancel.cancelled and self._stop_requested(job_id, lease):
                log.info("사용자 중단 요청에 이 턴의 엔진을 종료한다 : 작업 %d", job_id)
                cancel.cancel()

    def _beat(self, job_id: int, lease: str) -> None:
        """A failed write waits for the next interval; the thread also serves user stops."""
        try:
            self._queue.heartbeat(job_id, lease)
        except sqlite3.Error:
            log.warning("생존 표시 저장 실패 : 작업 %d", job_id, exc_info=True)

    def _stop_requested(self, job_id: int, lease: str) -> bool:
        try:
            return self._queue.stop_requested(job_id, lease)
        except sqlite3.Error:
            log.warning("중단 요청 조회 실패 : 작업 %d", job_id, exc_info=True)
            return False

    def _absorbed_by(self, context: RequestContext, buried: Sequence[RequestContext]) -> list[str]:
        """Reaction targets that settle with this turn: the messages buried behind it and
        the ones an earlier step of its chain, or a step buried here, already carried."""
        found = [*absorbed_targets(context), *queue_absorbed_targets(context)]
        for message in buried:
            found.append(reaction_ts(message))
            found.extend(absorbed_targets(message))
            found.extend(queue_absorbed_targets(message))
        own = reaction_ts(context)
        return [ts for ts in dict.fromkeys(found) if ts != own]

    def _hand_off_absorbed(self, job: Job, context: RequestContext) -> set[str]:
        """Moves the absorbed messages onto the resume step this turn queued, so they take the
        chain's final mark. Empty when nothing moved: the caller then settles them itself."""
        with self._lock:
            buried = list(self._skip_groups.get(context.key, []))
        targets = self._absorbed_by(context, buried)
        if not targets:
            return set()
        for attempt in range(ATTACH_ABSORBED_ATTEMPTS):
            try:
                attached = self._queue.attach_absorbed(
                    context.channel, next_step_ts(context), targets, fence=JobFence(job.id, job.lease),
                )
            except LeaseLostError:
                return set()
            except Exception:
                log.warning(
                    "흡수 메시지를 이어받기 단계에 싣지 못했다 (%d회째) : %s:%s",
                    attempt + 1, context.channel, context.ts, exc_info=True,
                )
                continue
            return set(targets) if attached else set()
        # Nothing was stored on the resume step, so no later step can settle these: the
        # caller marks them now rather than leaving them open forever.
        return set()

    def _finish(self, job: Job, context: RequestContext, outcome: HandleOutcome) -> None:
        mark: _Mark | None
        buried_mark: _Mark
        keeps_chain_open = outcome.resumed and (
            not outcome.ok or not (outcome.post_failed or outcome.answered or outcome.watching or outcome.silent)
        )
        handed = self._hand_off_absorbed(job, context) if keeps_chain_open else set()
        if outcome.resumed and not outcome.ok:
            # Handed to the queued resume: a failed row would be reopened by catch-up and run
            # the same request twice.
            recorded = self._queue.complete(job.id, True, outcome.failure, lease=job.lease)
            mark, buried_mark = None, self._markers.mark_failed
        elif outcome.post_failed or outcome.answered:
            # Completed rather than failed: a failed row is reopened on the
            # next catch-up and the engine would run the same turn again.
            recorded = self._queue.complete(job.id, True, outcome.failure, lease=job.lease)
            mark = buried_mark = self._markers.mark_failed
        elif outcome.ok and outcome.resumed and not outcome.watching and not outcome.silent:
            # Answered, with the rest queued: a done mark here would be wrong if the resume fails.
            recorded = self._queue.complete(job.id, True, "", lease=job.lease)
            mark, buried_mark = None, self._markers.mark_done
        elif outcome.ok:
            recorded = self._queue.complete(job.id, True, "", lease=job.lease)
            mark, buried_mark = self._pick_done_marks(outcome)
        else:
            recorded = self._queue.complete(job.id, False, outcome.failure, lease=job.lease)
            mark = buried_mark = self._markers.mark_failed
        if not recorded:
            # This attempt was already reclaimed and someone else is running the
            # request now. Marking it done would show the user a finished request
            # that is still in progress.
            log.warning(
                "이 점유의 결과가 아니라 표식을 안 단다 : %s:%s", context.channel, context.ts
            )
            return
        # Before the marks: the next job on this thread is claimable now, and marking takes several serial Slack calls.
        if self._notify_completed is not None:
            self._notify_completed()

        if mark is not None:
            mark(context.channel, reaction_ts(context))
        # Handling now runs on several threads while catch-up fills this from
        # the claim loop, so the read-and-clear is taken under the lock.
        with self._lock:
            buried_all = self._skip_groups.pop(context.key, [])
        for target in self._absorbed_by(context, buried_all):
            if target not in handed:
                buried_mark(context.channel, target)

    def _pick_done_marks(self, outcome: HandleOutcome) -> tuple[_Mark, _Mark]:
        """The mark for the request itself and the one for messages buried
        behind it.

        Silence wins over watching: a request answered with nothing has nothing
        to follow up on. Buried messages never get the watch mark — the watch
        job stores only the representative's ts and clears only that one, so a
        mark left on them stays forever and keeps catch-up picking the thread
        back up (codex review).
        """
        if outcome.silent:
            reason = outcome.silent_reason

            def silent(channel: str, ts: str) -> None:
                self._markers.mark_silent(channel, ts, reason)

            return silent, silent
        if outcome.watching:
            return self._markers.mark_watch, self._markers.mark_done
        return self._markers.mark_done, self._markers.mark_done

    def _complete_stopped(self, job: Job) -> bool:
        """A turn the user stopped is finished, not requeued: a requeue would run the stopped turn again."""
        if not self._queue.stop_requested(job.id, job.lease):
            return False
        if self._queue.complete(job.id, True, "", lease=job.lease):
            self._mark_ended(job, lambda channel, ts: self._markers.mark_silent(channel, ts, USER_STOPPED_REASON))
        return True

    def _mark_ended(self, job: Job, mark: _Mark) -> None:
        """Final mark for a job completed at shutdown, and for the messages merged into it."""
        channel, own = job.context.channel, reaction_ts(job.context)
        self._markers.clear_processing(channel, own)
        mark(channel, own)
        with self._lock:
            buried = self._skip_groups.pop(job.context.key, [])
        for target in self._absorbed_by(job.context, buried):
            mark(channel, target)

    def reclaim(self) -> ReclaimResult:
        # The jobs this process is handling are excluded: their heartbeat looks stale
        # after a system suspend, and requeueing them starts a second engine run on a
        # request that is still being answered.
        with self._lock:
            live = tuple(self._running)
        result = self._heartbeat.reclaim_stale(live)
        for context in result.requeued:
            # Back to queued, so the mark goes back to queued too -- unless a
            # watch is already running on that message.
            target = reaction_ts(context)
            self._markers.clear_processing(context.channel, target)
            if self._watch_jobs is not None and self._watch_jobs.active_watch(context.channel, target):
                self._markers.mark_watch(context.channel, target)
                continue
            self._markers.mark_waiting(context.channel, target)
        for context in result.failed:
            self._markers.mark_failed(context.channel, reaction_ts(context))
            with self._lock:
                buried = self._skip_groups.pop(context.key, [])
            for target in self._absorbed_by(context, buried):
                self._markers.mark_failed(context.channel, target)
        self._settle_orphans_once()
        return result

    def _settle_orphans_once(self) -> None:
        """Runs the orphan sweep until one pass reads every origin, at most
        ORPHAN_MARK_MAX_ATTEMPTS passes. A pass where a lookup failed is retried, since the
        mark it skipped would otherwise stay for good."""
        with self._lock:
            if self._orphans_checked or self._orphans_running:
                return
            self._orphans_running = True
            self._orphan_attempts += 1
        complete = False
        try:
            _, unreadable = self._settle_orphans()
            complete = unreadable == 0
        except Exception:
            log.warning("끝난 체인의 원 메시지 표식 정리 실패", exc_info=True)
        finally:
            with self._lock:
                self._orphans_running = False
                if complete or self._orphan_attempts >= ORPHAN_MARK_MAX_ATTEMPTS:
                    self._orphans_checked = True

    def settle_orphaned_resume_marks(self) -> int:
        """Settles an origin message a finished chain left on eyes or hourglass.

        The step's result is stored before its mark is placed, so a process that
        died in between leaves a finished chain whose origin still reads as in
        progress, and nothing else ever revisits it.
        """
        return self._settle_orphans()[0]

    def _settle_orphans(self) -> tuple[int, int]:
        """Returns how many origins were settled and how many are not settled yet (unreadable or
        still owned by an open job)."""
        settled = 0
        unreadable = 0
        tails = self._queue.resume_chain_tails(self._now() - ORPHAN_MARK_WINDOW_SEC)
        for tail in tails[-ORPHAN_MARK_MAX_LOOKUPS:]:
            channel = tail.context.channel
            for target in (reaction_ts(tail.context), *absorbed_targets(tail.context)):
                # A job still open on this very message marks it itself when it finishes; the
                # sweep is retried in case that job dies first.
                if self._queue.has_unfinished(channel, target):
                    unreadable += 1
                    continue
                marks = self._markers.current_marks(channel, target)
                if marks is None:
                    unreadable += 1
                    continue
                if not marks & IN_PROGRESS_MARKS:
                    continue
                if self._watch_jobs is not None and self._watch_jobs.active_watch(channel, target):
                    continue
                (self._markers.mark_done if tail.ok else self._markers.mark_failed)(channel, target)
                settled += 1
        if settled:
            log.warning("체인이 끝났는데 진행 표식이 남은 원 메시지 %d건을 정리했다", settled)
        return settled, unreadable

    def _admit(
        self, contexts: Sequence[RequestContext]
    ) -> tuple[list[RequestContext], set[tuple[str, str]]]:
        """Splits recovered requests into the ones the model still has to
        answer and the threads that ended here.

        An admin command never reaches the queue, so nothing else marks it.
        Without a mark the next sweep finds it again and runs it a second
        time (codex review).
        """
        if self._admin is None:
            return list(contexts), set()

        remaining: list[RequestContext] = []
        ended: set[tuple[str, str]] = set()
        for context in contexts:
            try:
                handled = self._admin.handled(context)
            except ClaimUnavailable:
                # Nobody ran it and nothing was marked, so the next sweep finds it
                # again. Left unmarked on purpose.
                log.warning("관리 명령 점유를 못 해 넘긴다 : %s:%s", context.channel, context.ts)
                ended.add((context.channel, context.thread_ts))
                continue
            except Exception as exc:  # noqa: BLE001 - see below
                # The dispatch may already have run part of the command before
                # raising, so passing it to the model would repeat those effects.
                log.warning("관리 명령 판정 실패 : %s:%s : %s", context.channel, context.ts, exc)
                self._markers.mark_failed(context.channel, context.ts)
                ended.add((context.channel, context.thread_ts))
                continue
            if handled:
                # The mark itself is AdminAdmission's job, so the socket path leaves
                # the same trace.
                ended.add((context.channel, context.thread_ts))
            else:
                remaining.append(context)
        return remaining, ended

    def _enqueue_new(self, contexts: Sequence[RequestContext]) -> list[RequestContext]:
        with self._lock:
            running_keys = {job.context.key for job in self._running.values()}
        pending_keys = {job.context.key for job in self._queue.pending()}

        accepted: list[RequestContext] = []
        for context in contexts:
            if context.key in pending_keys or context.key in running_keys:
                continue
            # Pass the attempt cap so a request that keeps failing isn't revived by
            # catch-up on every sweep.
            if self._queue.enqueue(context, max_attempts=self._settings.job_max_attempts):
                accepted.append(context)
                pending_keys.add(context.key)
        return accepted

    def retry_catchup(self) -> list[RetryStatus]:
        # A Slack channel-history call returning empty is usually transient; giving
        # up after one failure would leave the affected requests unhandled by any
        # path. Whether to alert on a long-unseen channel is left to the caller,
        # which knows the notification path — this just returns status.
        statuses = self._catchup.retry_pending()
        for status in statuses:
            if status.missed:
                # Same gate as the sweep below: a command found only on the retry is
                # still a command.
                self._enqueue_new(self._admit(status.missed)[0])
        return statuses

    def catch_up(self, channels: list[str], window_sec: float | None = None) -> CatchupReport:
        # Accepts an explicit window because an outage can outlast the default one,
        # which would otherwise leave the earlier part of the gap unswept.
        window = window_sec if window_sec is not None else self._settings.catchup_window_sec
        report = self._catchup.sweep(channels, window)
        # The socket path decides this before queueing; a request recovered here has to
        # meet the same decision or an admin command that arrived while the bot was
        # down goes to the model.
        missed, ended = self._admit(report.missed)
        accepted = self._enqueue_new(missed)

        # A representative that got filtered out (already pending/running) still
        # needs its buried messages tracked — otherwise they never get a reaction
        # mark, and the next catch-up picks one of them as its own representative
        # and answers something already answered.
        rep_key_by_thread = {
            (context.channel, context.thread_ts): context.key for context in missed
        }
        for buried in report.skipped:
            thread = (buried.channel, buried.thread_ts)
            rep_key = rep_key_by_thread.get(thread)
            if rep_key is not None:
                with self._lock:
                    self._skip_groups.setdefault(rep_key, []).append(buried)
            elif thread in ended:
                # Its representative was an admin command, so no job will ever finish
                # and mark these.
                self._markers.mark_done(buried.channel, buried.ts)

        return CatchupReport(missed=accepted, skipped=report.skipped, unchecked_channels=report.unchecked_channels)

    def shutdown(self) -> None:
        close_wake = getattr(self._wake, "close", None)
        if close_wake is not None:
            close_wake()
        # Interactive claude groups (teammates, tool children) must not outlive the process.
        # Background exits run their SessionEnd hooks (trace upload) first; the kill follows.
        drain_pending_exits()
        terminate_live_interactive()
        getattr(self._handler, "close_greeting", lambda: None)()
        terminate_live_stream_json()
        # Looked up before _running is cleared: it reads the running set.
        requester = self._requester_job()
        with self._lock:
            running = list(self._running.values())
            self._running.clear()
            self._started_at.clear()
        for job in running:
            if self._complete_stopped(job):
                continue
            if requester is not None and job.id == requester.id:
                # Requeued, the same turn would run again on the new process and write
                # the marker again (restart loop). Its reply is already out; it only
                # waited on the restart.
                # "Already out" only holds when the turn ended after writing the
                # marker. One still mid-answer is dropped here with no reply and no
                # retry, so it is logged by turn id.
                log.warning(
                    "재기동 요청 턴을 답 게시 확인 없이 종료 처리한다 : %s (유예 %.0f초)",
                    job.context.key,
                    self._requester_grace_sec,
                )
                if self._queue.complete(job.id, True, "", lease=job.lease):
                    self._mark_ended(job, self._markers.mark_done)
                continue
            if not self._queue.requeue(job.id, lease=job.lease):
                continue
            self._markers.clear_processing(job.context.channel, reaction_ts(job.context))
            self._markers.mark_waiting(job.context.channel, reaction_ts(job.context))
