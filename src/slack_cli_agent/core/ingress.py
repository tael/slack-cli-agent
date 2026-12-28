"""Receives Slack events and enqueues jobs. Does not call the engine — a
separate worker process consumes the queue for that.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import replace
from typing import Any, ClassVar

from ..admin.admission import AdminAdmission, ClaimUnavailable
from ..jobs.ports import JobQueue
from ..observability.notices import NoticeCatalog, NoticeKey
from ..reliability.dedup import DeduplicationTracker
from ..slack.assistant import AssistantPanel
from ..slack.attachments import AttachmentStore
from ..slack.gateway import SlackGateway
from ..slack.listener import EventListener
from ..slack.reactions import ReactionMarker
from .access import RequestAccess
from .channel_kind import is_direct_message_channel
from .context import RequestContext
from .fast_ack import FastAck
from .spawn import TaskSpawner
from .steering import SteeringIntake

log = logging.getLogger(__name__)

#: Wraps the DB calls on the event's critical path so they can't hold a socket handler
#: thread for the full lock timeout.
LockBudget = Callable[[], AbstractContextManager[None]]

# (emoji, channel, message_ts, actor)
ReactionCallback = Callable[[str, str, str, str], None]
# (channel, thread_ts, body)
ReplyCallback = Callable[[str, str, str], None]


class RejectedRequests:
    """Requests this process failed to store, so a later delivery of the same
    one knows to clear the failure mark it left."""

    def __init__(self, max_entries: int = 200) -> None:
        self._keys: set[tuple[str, str]] = set()
        self._max = max_entries
        self._lock = threading.Lock()

    def add(self, channel: str, ts: str) -> None:
        with self._lock:
            if len(self._keys) >= self._max:
                self._keys.clear()
            self._keys.add((channel, ts))

    def discard_key(self, channel: str, ts: str) -> bool:
        with self._lock:
            key = (channel, ts)
            if key not in self._keys:
                return False
            self._keys.discard(key)
            return True


class IngressService:
    def __init__(
        self,
        listener: EventListener,
        # No default: this is the only place the access check runs, so an assembly that
        # could leave it out would answer any third party and any DM sender.
        access: RequestAccess,
        # No default: a default here would be a second place deciding what the incoming
        # body looks like, and an assembly that forgets it would drop every mention.
        strip_self_mention: Callable[[str], str],
        dedup: DeduplicationTracker,
        queue: JobQueue,
        reactions: ReactionMarker,
        attachments: AttachmentStore,
        # The same object the worker gets: without it a command received while the bot
        # was down would reach the model through catch-up.
        admin: AdminAdmission,
        reply: ReplyCallback,
        allowed_reactions: frozenset[str],
        on_reaction: ReactionCallback,
        spawn: TaskSpawner,
        # No default: the empty-body reply and the restart notice are the only
        # things standing between a content-free mention and an engine turn,
        # and an assembly that left the catalog out would silently drop both.
        notices: NoticeCatalog,
        # Retry cap for a failed job; 0 means unlimited. Takes just this value rather
        # than the whole settings object since ingress doesn't need anything else from it.
        job_max_attempts: int = 0,
        # Slack acks the socket event before this runs, so it never redelivers a request
        # that failed here — this retry is the only recovery.
        enqueue_attempts: int = 3,
        sleep: Callable[[float], None] = time.sleep,
        # None keeps the database's own long lock wait, which is right for
        # every caller that is not on a socket handler thread.
        lock_budget: LockBudget | None = None,
        # None means this bot has no agent panel wiring; the event is then
        # neither subscribed to nor handled.
        assistant: AssistantPanel | None = None,
        # None means this caller has no shutdown flag to read, so no restart
        # notice goes out. The request is queued either way.
        is_shutting_down: Callable[[], bool] | None = None,
        # Registered after the core handlers so a plugin sees an event only once the
        # core has taken it.
        extra_handlers: Sequence[tuple[str, Callable[[Mapping[str, Any]], None]]] = (),
        # (channel, user, text) for a DM the access check refused. None keeps such a
        # DM silent.
        dm_reply: Callable[[str, str, str], None] | None = None,
        # (channel, user, text) for a refused DM when dm_reply is off: the
        # attempt is only recorded, for the daily DM report. None drops it.
        dm_attempt: Callable[[str, str, str], None] | None = None,
        # None leaves the first ack to the worker.
        fast_ack: FastAck | None = None,
    ) -> None:
        self._listener = listener
        self._access = access
        self._strip_self_mention = strip_self_mention
        self._dedup = dedup
        self._queue = queue
        self._reactions = reactions
        self._attachments = attachments
        self._admin = admin
        self._reply = reply
        self._allowed_reactions = allowed_reactions
        self._on_reaction = on_reaction
        self._spawn = spawn
        self._notices = notices
        self._job_max_attempts = job_max_attempts
        self._enqueue_attempts = max(1, enqueue_attempts)
        self._on_stored: Callable[[], None] | None = None
        self._not_accepted = RejectedRequests()
        self._sleep = sleep
        self._lock_budget = lock_budget
        self._clock = time.monotonic
        self._wall_clock = time.time
        self._assistant = assistant
        self._is_shutting_down = is_shutting_down
        self._extra_handlers = tuple(extra_handlers)
        self._dm_reply = dm_reply
        self._dm_attempt = dm_attempt
        self._fast_ack = fast_ack
        self._steering: SteeringIntake | None = None

    def set_steering(self, steering: SteeringIntake) -> None:
        """Gives a message that arrives while its thread's turn runs a second route into that turn."""
        self._steering = steering

    def register(self, gateway: SlackGateway) -> None:
        gateway.on("app_mention", self.handle_app_mention)
        gateway.on("message", self.handle_message)
        gateway.on("reaction_added", self.handle_reaction)
        gateway.on("agent_session_stopped", self.handle_agent_session_stopped)
        if self._assistant is not None:
            gateway.on("assistant_thread_started", self.handle_assistant_thread_started)
        for event_type, handler in self._extra_handlers:
            gateway.on(event_type, handler)

    def handle_app_mention(self, event: Mapping[str, Any]) -> None:
        received_at = self._wall_clock()
        self._process(self._received(self._listener.from_app_mention(event), received_at), event, mentioned=True)

    def handle_message(self, event: Mapping[str, Any]) -> None:
        received_at = self._wall_clock()
        # Ahead of the listener: its human-message filter drops channel_join,
        # and the join event may carry this bot's bot_id.
        joined = self._access.self_join(event)
        if joined is not None:
            channel, inviter = joined
            self._spawn.spawn(
                f"초대:{channel}",
                lambda: self._access.call_owner(channel, inviter, "", "invite"),
            )
            return
        self._process(self._received(self._listener.from_message(event), received_at), event)

    def handle_assistant_thread_started(self, event: Mapping[str, Any]) -> None:
        if self._assistant is None:
            return
        thread = event.get("assistant_thread") or {}
        # The panel opens a DM, so the same rule applies. Greeting someone the
        # bot will then ignore only tells a stranger it is here. The original
        # has no panel, so this follows its DM rule rather than a rule of its own.
        if not self._access.allows(
            str(thread.get("channel_id") or ""), str(thread.get("user_id") or "")
        ):
            return
        self._assistant.thread_started(event)

    def handle_agent_session_stopped(self, event: Mapping[str, Any]) -> None:
        """The stop button of the agent status: asks the worker to end the running turn of that thread.

        No dedup key is used (the event has no message ts); a repeat is a no-op because the
        mark is set only while the claim does not carry it. A queued job is left alone.
        """
        channel = str(event.get("channel") or "")
        thread_ts = str(event.get("thread_ts") or "")
        user = str(event.get("user") or "")
        if not channel or not thread_ts:
            return
        requester = self._queue.running_requester(channel, thread_ts)
        if requester is None:
            log.info("중단 요청이 왔으나 실행 중인 턴이 없다 : %s %s", channel, thread_ts)
            return
        if not self._access.may_stop(channel, user, requester):
            log.info("중단 권한이 없어 요청을 무시한다 : %s %s : %s", channel, thread_ts, user)
            return
        if self._queue.request_stop(channel, thread_ts, requester):
            log.info("사용자 중단을 요청했다 : %s %s : %s", channel, thread_ts, user)

    def handle_reaction(self, event: Mapping[str, Any]) -> None:
        # Caught here so one bad event doesn't stop future reaction events from being handled.
        try:
            result = self._listener.from_reaction(event, self._allowed_reactions)
            if result is None:
                return
            # A review calls the engine and takes minutes; running it here
            # would block every other Slack event for that whole time.
            self._spawn.spawn(f"점검:{result[0]}", lambda: self._on_reaction(*result))
        except Exception:
            log.exception("리액션 이벤트 처리 실패: %s", event.get("reaction"))

    def _answers_refused_dm(self, ctx: RequestContext, event: Mapping[str, Any]) -> bool:
        """A person's refused DM with words in it, when DM replies are on.
        A bot's DM is never answered: two bots would answer each other."""
        return self._dm_reply is not None and self._is_person_dm(ctx, event)

    def _is_person_dm(self, ctx: RequestContext, event: Mapping[str, Any]) -> bool:
        return (
            is_direct_message_channel(ctx.channel)
            and bool(ctx.user)
            and not event.get("bot_id")
            and not ctx.from_bot
            and bool((ctx.text or "").strip())
        )

    @staticmethod
    def _received(ctx: RequestContext | None, at: float) -> RequestContext | None:
        return None if ctx is None else ctx.with_received(at)

    def _process(
        self, ctx: RequestContext | None, event: Mapping[str, Any], *, mentioned: bool = False
    ) -> None:
        # Exceptions are swallowed (one queue-storage failure shouldn't block all
        # later requests) but always logged, so a dropped request is distinguishable
        # from nothing having happened.
        try:
            if ctx is None:
                return
            if self._dedup.already_seen_event(ctx.channel, ctx.ts):
                return
            # Ahead of admin dispatch, so a third party cannot run commands either.
            if not self._access.allows(ctx.channel, ctx.user, ctx.bot_id):
                if mentioned and not event.get("bot_id"):
                    self._access.call_owner(ctx.channel, ctx.user, ctx.thread_ts, "mention")
                elif self._answers_refused_dm(ctx, event):
                    # Off the socket thread: the turn takes as long as a request.
                    dm = self._dm_reply
                    assert dm is not None
                    dm_channel, dm_user = ctx.channel, ctx.user
                    dm_text = self._strip_self_mention(ctx.text)
                    self._spawn.spawn(f"DM:{dm_user}", lambda: dm(dm_channel, dm_user, dm_text))
                elif self._dm_attempt is not None and self._is_person_dm(ctx, event):
                    try:
                        self._dm_attempt(ctx.channel, ctx.user, self._strip_self_mention(ctx.text))
                    except Exception:
                        log.exception("DM 시도 기록 실패: %s", ctx.user)
                return

            # raw_text is kept because the reply header is drawn from it: the body with
            # the self-mention stripped reads as a message addressed to nobody.
            ctx = replace(
                ctx, text=self._strip_self_mention(ctx.text),
                extra={**dict(ctx.extra), "raw_text": ctx.text},
            )

            # Asked back instead of queued, so a mention with no request in it never
            # costs an engine turn. A message with attachments is queued even with no
            # words: a voice memo usually arrives as a mention alone.
            if ctx.has_no_request:
                self._reply(
                    ctx.channel, ctx.thread_ts, self._notices.render(NoticeKey.ASK_WHAT)
                )
                return

            self._warn_if_restarting(ctx)

            # Inside the budget: the check writes a claim row, and a socket handler
            # thread waiting on that lock holds up every later event.
            try:
                with self._budget():
                    if self._admin.handled(ctx):
                        return
            except ClaimUnavailable:
                # Nobody ran the command. The dedup record is dropped so a redelivery
                # gets through, and the user is told, because catch-up only reaches
                # back one window.
                self._dedup.forget_event(ctx.channel, ctx.ts)
                self._report_not_accepted(ctx)
                return

            # After admin dispatch: a command alone does not register the channel.
            self._access.register_owner_channel(ctx.channel, ctx.user, ctx.thread_ts, unaddressed=ctx.unaddressed)

            request = ctx
            standby: bool | None = None
            try:
                request = self._merge_attachments(ctx, event)
                request, standby = self._decide_standby(request)
                with self._budget():
                    queued = self._store(request)
            except Exception:
                # The dedup record was made before this point, so leaving it would block
                # a later redelivery too. Past the admin dispatch, nothing here has an
                # effect outside the queue, so re-running the same event is safe.
                self._dedup.forget_event(request.channel, request.ts)
                self._report_not_accepted(request)
                raise
            if not queued:
                # Already queued — don't mark it twice.
                return
            self._clear_not_accepted(request)
            self._offer_steering(request, standby)
            self._start_fast_ack(request)
            try:
                with self._budget():
                    self._mark_accepted(request, standby)
            except Exception as exc:  # noqa: BLE001 - the request is already queued
                # Reporting this as a failed intake would be wrong: the job is in the
                # queue and the worker will run it. Only the reaction is missing.
                log.warning("접수 표식을 달지 못했다 : %s:%s : %s", request.channel, request.ts, exc)
        except Exception:
            channel = ctx.channel if ctx is not None else event.get("channel")
            ts = ctx.ts if ctx is not None else event.get("ts")
            log.exception("요청 접수 실패: %s:%s", channel, ts)

    def _warn_if_restarting(self, ctx: RequestContext) -> None:
        """Tells the caller the reply will be late when a restart is under way.

        The queue below is durable, so the request itself is kept either way,
        and a failed notice must not cost the request — hence the catch.
        """
        if self._is_shutting_down is None or not self._is_shutting_down():
            return
        try:
            self._reply(ctx.channel, ctx.thread_ts, self._notices.render(NoticeKey.RESTART))
        except Exception as exc:  # noqa: BLE001 - the request still gets queued below
            log.warning("재시작 안내를 보내지 못했다 : %s", exc)

    @contextmanager
    def _budget(self) -> Iterator[None]:
        with self._lock_budget() if self._lock_budget is not None else nullcontext():
            yield

    def _store(self, ctx: RequestContext) -> bool:
        last: Exception | None = None
        for attempt in range(self._enqueue_attempts):
            started = self._clock()
            try:
                stored = self._queue.enqueue(ctx, max_attempts=self._job_max_attempts)
                self._wake_worker(stored)
                return stored
            except Exception as exc:  # noqa: BLE001 - any storage error is worth one more try
                last = exc
                log.warning("요청 적재 실패, 다시 시도한다 (%d회차) : %s", attempt + 1, exc)
                if attempt + 1 < self._enqueue_attempts:
                    self._sleep(self._enqueue_retry_wait_sec * (attempt + 1))
            finally:
                self._warn_if_slow(self._clock() - started, attempt + 1)
        raise last if last is not None else RuntimeError("요청을 적재하지 못했다")

    def set_on_stored(self, notify: Callable[[], None]) -> None:
        """Called after each stored job to wake the worker's idle wait; failures are logged, not raised."""
        self._on_stored = notify

    def _wake_worker(self, stored: bool) -> None:
        if not stored or self._on_stored is None:
            return
        try:
            self._on_stored()
        except Exception:
            log.warning("작업자 깨우기에 실패했다", exc_info=True)

    def _warn_if_slow(self, elapsed: float, attempt: int) -> None:
        """Logs a store that succeeded only after a long wait.

        That wait is what holds the handler thread, and without this line the
        only visible signal is the lock timeout expiring.
        """
        if elapsed >= self._slow_enqueue_sec:
            log.warning("요청 적재가 오래 걸렸다 (%d회차, %.2f초)", attempt, elapsed)

    #: Backoff step between store attempts. Short — the socket handler is
    #: blocked while this runs and Slack's other events wait behind it.
    _enqueue_retry_wait_sec: ClassVar[float] = 0.1

    #: Above this one store attempt is worth a line even when it succeeds.
    _slow_enqueue_sec: ClassVar[float] = 0.5

    def _report_not_accepted(self, ctx: RequestContext) -> None:
        try:
            self._not_accepted.add(ctx.channel, ctx.ts)
            self._reactions.mark_failed(ctx.channel, ctx.ts)
            self._reply(
                ctx.channel, ctx.thread_ts,
                "요청을 접수하지 못했습니다. 다시 불러 주십시오.",
            )
        except Exception as exc:  # noqa: BLE001 - a failed notice must not hide the original failure
            log.warning("접수 실패 안내를 보내지 못했다 : %s", exc)

    def _clear_not_accepted(self, ctx: RequestContext) -> None:
        """Drops the failure mark a previous rejected delivery left behind.

        Without this the message carries both x and the processing mark while
        the retry runs, which reads as failed and running at once.
        Only for requests this process rejected — clearing unconditionally
        would add a Slack call to every single request.
        """
        if self._not_accepted.discard_key(ctx.channel, ctx.ts):
            self._reactions.remove(ctx.channel, ctx.ts, "x")

    def _offer_steering(self, ctx: RequestContext, standby: bool | None) -> None:
        """Only after the job is stored, so a message handed to the running turn is never lost
        when the store fails, and only when something may be running on the thread."""
        if self._steering is None or standby is False:
            return
        try:
            with self._budget():
                if self._steering.offer(ctx):
                    log.info("진행 중인 턴에 메시지를 전했다 : %s:%s", ctx.channel, ctx.ts)
        except (OSError, sqlite3.Error, ValueError) as exc:
            log.warning("진행 중 턴 전달을 건너뛴다 : %s:%s : %s", ctx.channel, ctx.ts, exc)

    def _start_fast_ack(self, ctx: RequestContext) -> None:
        """Only for a request this process just stored, so a duplicate, command or refusal never gets one."""
        if self._fast_ack is not None:
            self._fast_ack.start(ctx)

    def _decide_standby(self, ctx: RequestContext) -> tuple[RequestContext, bool | None]:
        """Whether the request has to wait, asked before it is stored.

        The queue serializes per thread_ts, so a request waits exactly when
        another unfinished job already holds its thread; its own row is not in
        the table yet. A request that does not wait is stamped as already marked,
        so the worker leaves its eyes alone. None means the lookup failed: no
        stamp, and the worker marks it when it starts.
        """
        try:
            with self._budget():
                blocked = bool(self._queue.blocked_on_thread(ctx.thread_ts, ctx.ts))
        except Exception as exc:  # noqa: BLE001 - the request is not stored yet, but a failed lookup is only a missing mark
            log.warning("접수 표식을 달지 못했다 : %s:%s : %s", ctx.channel, ctx.ts, exc)
            return ctx, None
        if blocked:
            return ctx, True
        return ctx.with_first_reaction(self._wall_clock()), False

    def _mark_accepted(self, ctx: RequestContext, standby: bool | None) -> None:
        """One mark, not both: hourglass if it has to wait, eyes if not.

        Marking both made hourglass meaningless — every request carried it.
        """
        if standby is None:
            return
        if standby:
            self._reactions.mark_waiting(ctx.channel, ctx.ts)
        else:
            self._reactions.mark_processing(ctx.channel, ctx.ts)

    def _merge_attachments(
        self, ctx: RequestContext, event: Mapping[str, Any]
    ) -> RequestContext:
        files, missed = self._attachments.download(event)
        if not event.get("files") and ctx.text.strip():
            # A text reply in a thread may ask about the photo on the thread's first message.
            files = self._attachments.thread_root_files(event)
        if not files:
            return replace(ctx, missed_files=missed) if missed else ctx
        return replace(ctx, files=files, missed_files=missed)
