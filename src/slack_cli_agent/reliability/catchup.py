"""Catch-up: recovers mentions that arrived while the socket was disconnected.

A persistent job queue handles other restart-recovery cases, but messages
that arrive during a socket outage never produce an event to queue in the
first place — the only way to recover them is to re-read Slack history.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from ..config.settings import RuntimeSettings
from ..core.channel_kind import is_direct_message_channel
from ..core.context import VIA_APP_KEY, RequestContext
from ..core.result import Outcome
from ..guard.mentions import PeerExchangeLimiter, calls_other_bot, talking_to_peer
from ..guard.watch import WATCH_MARK_EMOJI
from ..observability.notices import NoticeCatalog
from ..slack.attachments import AttachmentStore
from ..slack.blocks import event_body
from ..slack.gate import ResponseGate
from ..slack.identity import BotIdentity
from ..slack.mentions import SelfMentionStripper
from ..slack.message_kind import HUMAN_SUBTYPES, MessageKind, owner_via_app
from ..slack.policy import addresses_someone_else
from ..slack.reactions import SILENT_REASON_EMOJI
from .pending_store import MemoryPendingChannelStore, PendingChannelStore
from .ports import HistoryReader

_UNKNOWN_IDENTITY_REASON = "봇 신원을 몰라 부름 판정 불가"

SILENT_MARK_EMOJI = "zipper_mouth_face"
DONE_EMOJI: frozenset[str] = frozenset({"white_check_mark", SILENT_MARK_EMOJI})
# Reason emojis are common human reactions, so they count as done only when
# this bot put them there.
SILENT_REASON_MARKS: frozenset[str] = frozenset(SILENT_REASON_EMOJI.values())
# Marks this bot puts on a request it posted a reply to.
REPLIED_MARKS: frozenset[str] = frozenset({"white_check_mark", WATCH_MARK_EMOJI})

# Retry backoff (seconds). History reads returning empty is usually transient,
# so retries start fast and back off.
CATCHUP_RETRY_BACKOFF: tuple[int, ...] = (30, 60, 120, 300, 600)
CATCHUP_ALERT_AFTER_SEC: float = 1800
CATCHUP_MAX_THREADS_PER_CHANNEL = 60

# Slack errors meaning the bot cannot see the channel at all. Nothing can reach
# the bot there, so there is nothing to recover and nothing to retry.
_UNREADABLE_CHANNEL_ERRORS = frozenset({"not_in_channel", "channel_not_found"})

log = logging.getLogger(__name__)


def _slack_error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if response is None:
        return ""
    try:
        return str(response.get("error") or "")
    except AttributeError:
        return ""


def reactions_on(msg: Mapping[str, Any]) -> set[str]:
    return {r.get("name") for r in (msg.get("reactions") or []) if r.get("name")}


def already_handled(msg: Mapping[str, Any], bot_user_id: str = "") -> bool:
    # eyes/hourglass can be left behind by a process that died mid-handling,
    # so they don't count as done. A human manually adding white_check_mark
    # also counts, since that's the only way to manually wave off a message.
    if reactions_on(msg) & DONE_EMOJI:
        return True
    if not bot_user_id:
        return False
    return any(
        r.get("name") in SILENT_REASON_MARKS and bot_user_id in (r.get("users") or [])
        for r in (msg.get("reactions") or [])
    )


def replied_to(msg: Mapping[str, Any], bot_user_id: str) -> bool:
    return any(
        r.get("name") in REPLIED_MARKS and bot_user_id in (r.get("users") or [])
        for r in (msg.get("reactions") or [])
    )


def unanswered(
    thread: Sequence[Mapping[str, Any]],
    asked: Sequence[Mapping[str, Any]],
    *,
    is_self: Callable[[Mapping[str, Any]], bool],
    is_notice: Callable[[str | None], bool],
    marked: Collection[Any] = (),
) -> list[Mapping[str, Any]]:
    """Filters to only the messages that never got a reply.

    Pairs requests to replies in arrival order, since the bot handles one
    request per thread at a time — treating "any later bot reply" as
    covering an earlier request would wrongly mark it answered.

    `marked` holds the requests the bot's own reaction shows it replied to.
    They take a reply ahead of older unmarked requests, and share it, since
    requests merged into one turn get one reply between them. They need not be
    in `asked`.
    """
    waiting = {m.get("ts") for m in asked}
    pending: list[Any] = []
    pending_marked: list[Any] = []
    answered: set[Any] = set()
    prev_bot = False
    for x in sorted(thread, key=lambda m: float(m.get("ts") or 0)):
        if is_self(x):
            if is_notice(x.get("text")):
                continue
            if not prev_bot:
                if pending_marked:
                    answered.update(pending_marked)
                    pending_marked.clear()
                elif pending:
                    answered.add(pending.pop(0))
            prev_bot = True
            continue
        if x.get("bot_id") and x.get("ts") not in waiting and x.get("ts") not in marked:
            continue  # another bot's message; not an ask to us or our reply
        prev_bot = False
        if x.get("ts") in marked:
            pending_marked.append(x.get("ts"))
        elif x.get("ts") in waiting:
            pending.append(x.get("ts"))
    return [m for m in asked if m.get("ts") not in answered]


@dataclass(frozen=True)
class CatchupReport:
    """Result of one `sweep` run."""

    missed: list[RequestContext]
    """Representative requests to enqueue. Enqueueing itself is the caller's job."""
    skipped: list[RequestContext]
    """Requests in the same thread superseded by a representative."""
    unchecked_channels: list[str]
    """Channels whose history couldn't be confirmed this round."""


class StuckCause:
    """Why a channel stayed on the retry list, so the owner alert can say so."""

    EMPTY_HISTORY = "empty_history"
    """Slack kept returning an empty channel history."""
    UNKNOWN_IDENTITY = "unknown_identity"
    """The bot's own identity is unknown, so mentions can't be judged."""
    UNREADABLE_THREAD = "unreadable_thread"
    """Some thread couldn't be read to its last page (failed page or page cap)."""


@dataclass(frozen=True)
class RetryStatus:
    """Status `retry_pending` returns for one channel."""

    channel: str
    stuck_sec: float
    alert: bool
    missed: tuple[RequestContext, ...] = ()
    cause: str = StuckCause.EMPTY_HISTORY
    """One of StuckCause; picks the owner alert's explanation."""
    unreadable_threads: int = 0
    """Threads left undecided this round when cause is UNREADABLE_THREAD."""


class CatchupService:
    def __init__(
        self,
        *,
        history: HistoryReader,
        gate: ResponseGate,
        notices: NoticeCatalog,
        settings: RuntimeSettings,
        identity: BotIdentity,
        now: Callable[[], float] = time.time,
        started_at: float | None = None,
        attachments: AttachmentStore | None = None,
        is_bot: Callable[[str], bool] = lambda _user_id: False,
        bot_user_of: Callable[[str], str] = lambda _bot_id: "",
        peer_limiter: PeerExchangeLimiter | None = None,
        pending_store: PendingChannelStore | None = None,
        owner_user_id: str = "",
    ) -> None:
        self._owner_user_id = owner_user_id
        self._history = history
        self._gate = gate
        self._notices = notices
        self._settings = settings
        self._identity = identity
        self._attachments = attachments
        # The live path strips this through ingress. Built from the same class
        # so a body recovered here reads like one received on the socket.
        self._self_mention = SelfMentionStripper(identity)
        self._now = now
        self._started_at = started_at if started_at is not None else now()
        self._pending_store = pending_store or MemoryPendingChannelStore()
        # channel -> (first-failure time, attempt count, last-check time)
        self._pending: dict[str, tuple[float, int, float, float]] = self._pending_store.load()
        self._kind = MessageKind()
        # The default treats nobody as a bot, which keeps the older behavior
        # for a caller that doesn't wire it.
        self._is_bot = is_bot
        # bots.info lookup for a bot_id-only post, the same correction the
        # live path makes. Without it a recovered peer request had an empty
        # asker: no controller trust, asker_is_bot False, and AddresseeGuard
        # stripping the mention the peer needs.
        self._bot_user_of = bot_user_of
        # A peer mention the live path dropped over the bot-to-bot cap gets no
        # mark, so without this the next catch-up answered it anyway.
        self._peer_limiter = peer_limiter
        self._unreadable_logged: set[str] = set()

    _BOT_POST_SUBTYPES = frozenset({"bot_message"}) | HUMAN_SUBTYPES

    def _peer_request(self, msg: Mapping[str, Any]) -> bool:
        """Whether another bot named this bot in this message.

        Dropping every bot-authored message would leave a peer's call cut off
        by a restart unanswered: no human is in that thread to ask again.
        """
        if not msg.get("bot_id") or self._identity.is_self(msg):
            return False
        subtype = msg.get("subtype")
        if subtype and subtype not in self._BOT_POST_SUBTYPES:
            return False
        return self._identity.is_mentioned(event_body(msg))

    def find_missed(self, channel: str, window: float) -> Outcome[list[RequestContext]]:
        """Finds mentions that never got a reply, including thread replies.

        Unknown when any thread in the window could not be read in full;
        sweep and retry_pending use _scan to keep the rest of the channel.
        """
        outcome, undecided = self._scan(channel, window)
        if outcome.is_found and undecided:
            return Outcome.unknown("스레드를 끝까지 읽지 못해 판정 불가")
        return outcome

    def _scan(self, channel: str, window: float) -> tuple[Outcome[list[RequestContext]], int]:
        """Returns the missed mentions found and how many threads were undecidable.

        One unreadable thread (a failed later page, or the page cap on a long
        thread) must not throw away the rest of the channel. Returning early
        would leave every other thread's missed mention unrecovered until the
        retry gives up with an alert. The caller still keeps the channel on the
        retry list while the count is non-zero.
        """
        if not self._identity.known:
            # Without identity we can't judge what counts as a mention. Returning
            # an empty list here would look the same as "nothing missed" and this
            # round would drop out of retry, so the gap never gets recovered.
            return Outcome.unknown(_UNKNOWN_IDENTITY_REASON), 0

        now = self._now()
        oldest = now - window
        # A thread's parent can be old while a reply just landed, so look back
        # further than the catch-up window itself when discovering threads.
        discover = now - max(window, self._settings.catchup_thread_lookback_sec)

        hist = self._history.read_history(channel, discover, CATCHUP_MAX_THREADS_PER_CHANNEL)
        if hist is None:
            # Can't tell an empty result apart from a Slack-side glitch.
            return Outcome.unknown("기록을 여러 번 읽어도 비어 판정 불가"), 0

        # (asking message, its thread, was the bot directly mentioned)
        candidates: list[tuple[Mapping[str, Any], str, bool]] = []
        undecided = 0

        for msg in hist:
            ts = str(msg.get("ts") or "")
            thread_ts = str(msg.get("thread_ts") or ts)
            has_thread = bool(msg.get("thread_ts")) or msg.get("reply_count")

            if has_thread:
                latest = float(msg.get("latest_reply") or ts or 0)
                if latest < oldest:
                    continue
                full = self._history.read_full_thread(channel, thread_ts, 50)
                if full is None:
                    # A truncated thread may be missing the bot's latest
                    # reply, so it can't be judged. Count it so the channel
                    # stays on the retry list, and keep scanning the others.
                    undecided += 1
                    continue
                if not full:
                    continue
                thread = full
            else:
                if float(ts or 0) < oldest:
                    continue
                thread = [msg]

            # Same rewrite as the live path, before any human/bot judgment below.
            thread = [
                owner_via_app(x, owner_user_id=self._owner_user_id, is_self=self._identity.is_self)
                for x in thread
            ]

            asked: list[Mapping[str, Any]] = []
            bot_in_thread = any(self._identity.is_self(x) for x in thread)
            # Tracks, per human message, whether the bot had just asked a
            # clarifying question right before it.
            asked_before: dict[Any, bool] = {}
            pending_ask = False
            for x in thread:
                if x.get("bot_id"):
                    if self._identity.is_self(x):
                        pending_ask = self._gate.asked_back(x.get("text") or "")
                else:
                    asked_before[x.get("ts")] = pending_ask
            for m in thread:
                peer = self._peer_request(m)
                if not peer and not self._kind.is_human(m):
                    continue
                # The body, not `text`: a rich post's `text` is only its
                # notification preview, so a mention mid-body went unseen.
                text = event_body(m)
                called = self._identity.is_mentioned(text)
                bot_asked = asked_before.get(m.get("ts"), False)
                # Same rule the live path applies in ResponsePolicy. Without
                # it here, a message addressed to another bot is skipped live
                # and then picked up on the next catch-up round instead.
                if not called and addresses_someone_else(text):
                    continue
                if not called and not (
                    bot_in_thread and self._gate.worth_answering(text, bot_asked)
                ):
                    continue
                # A message naming another bot anywhere is that bot's, and so
                # is an unnamed follow-up after a human last addressed another
                # bot. The live path skips both.
                if not called and calls_other_bot(self._is_bot, self._identity.user_id, text):
                    continue
                if (
                    not called
                    and not bot_asked
                    and talking_to_peer(
                        thread,
                        is_bot=self._is_bot,
                        self_id=self._identity.user_id,
                        upto_ts=str(m.get("ts") or ""),
                    )
                ):
                    continue
                if float(m.get("ts", 0)) < oldest:
                    continue
                # A message that just arrived may still be in flight; the
                # grace period only applies to messages from before this
                # process started.
                mts = float(m.get("ts", 0))
                if mts >= self._started_at and mts > now - self._settings.catchup_grace_sec:
                    continue
                if already_handled(m, self._identity.user_id):
                    continue
                asked.append(m)

            # Taken from the whole thread: a finished request owns its reply
            # even when it is outside the window or no longer passes the filters.
            marked = {x.get("ts") for x in thread if replied_to(x, self._identity.user_id)}
            for m in unanswered(
                thread, asked, is_self=self._identity.is_self, is_notice=self._notices.is_notice, marked=marked
            ):
                called = self._identity.is_mentioned(event_body(m))
                candidates.append((m, thread_ts, called))

        missed: list[RequestContext] = []
        seen: set[tuple[str, Any]] = set()
        for m, thread_ts, called in candidates:
            key = (channel, m.get("ts"))
            if key in seen:
                continue
            seen.add(key)
            bot_id = str(m.get("bot_id") or "")
            recovered = RequestContext(
                channel=channel,
                user=m.get("user") or self._bot_user_of(bot_id),
                ts=str(m.get("ts")),
                thread_ts=str(thread_ts),
                # The whole body; a rich post's `text` is a one-line preview.
                text=self._self_mention.remove_self(event_body(m)),
                # Raw event files carried through untouched; downloading here
                # would fetch every candidate's attachment even though only
                # the thread's representative survives _pick_representatives.
                files=tuple(m.get("files") or ()),
                unfurl_attachments=tuple(m.get("attachments") or ()),
                missed_files=0,
                is_direct_message=is_direct_message_channel(channel),
                # Mirrors listener.py's from_app_mention (mentioned ->
                # unaddressed=False) vs from_message (thread continuation
                # without a mention -> True). Left unset, SilenceRuleSection
                # never applies to a recovered continuation.
                unaddressed=not called,
                # The fields the live listener sets. extra's bot_id is what the
                # bot-to-bot cap counts in _pick_representatives; raw_text feeds the
                # bot-addressed arrow at the head of the current line.
                from_bot=bool(bot_id),
                bot_id=bot_id,
                extra={
                    **({"bot_id": bot_id} if bot_id else {}),
                    **({VIA_APP_KEY: True} if m.get(VIA_APP_KEY) else {}),
                    "raw_text": event_body(m),
                },
            )
            # The socket path asks back instead of queueing this; without the
            # same judgment here the call costs an engine turn anyway, just
            # one outage later.
            if recovered.has_no_request:
                continue
            missed.append(recovered)
        missed.sort(key=lambda c: float(c.ts))
        return Outcome.found(missed), undecided

    def _scan_isolated(
        self, channel: str, window: float
    ) -> tuple[Outcome[list[RequestContext]], int] | None:
        """Scans one channel so its read failure never reaches the others.

        Returns None for a channel the bot cannot see; there is nothing to
        retry there. Any other failure is reported as unknown, which keeps the
        channel on the retry list.
        """
        try:
            return self._scan(channel, window)
        except Exception as exc:  # noqa: BLE001 - one channel's failure stays with it
            code = _slack_error_code(exc)
            if code in _UNREADABLE_CHANNEL_ERRORS:
                if channel not in self._unreadable_logged:
                    self._unreadable_logged.add(channel)
                    log.warning("catchup 건너뜀 : %s 을 읽을 수 없다 (%s)", channel, code)
                return None
            log.warning("catchup 기록 조회 실패 : %s (%s), 재시도로 넘긴다", channel, code or exc)
            return Outcome.unknown("기록 조회 중 예외"), 0

    def sweep(self, channels: list[str], window: float) -> CatchupReport:
        """Finds missed requests across all registered channels."""
        missed: list[RequestContext] = []
        skipped: list[RequestContext] = []
        unchecked: list[str] = []

        for channel in channels:
            scanned = self._scan_isolated(channel, window)
            if scanned is None:
                continue
            outcome, undecided = scanned
            if outcome.is_unknown:
                unchecked.append(channel)
                continue

            representatives, rest = self._pick_representatives(outcome.value())
            missed.extend(representatives)
            skipped.extend(rest)
            if undecided:
                unchecked.append(channel)

        if unchecked:
            self._queue_retry(unchecked, window)
        else:
            self._pending.clear()
            self._pending_store.clear()

        return CatchupReport(missed=missed, skipped=skipped, unchecked_channels=unchecked)

    def _pick_representatives(
        self, found: list[RequestContext]
    ) -> tuple[list[RequestContext], list[RequestContext]]:
        """Keeps only the newest missed message per thread as a representative.

        The representative's reply restores the full thread context, so
        answering per-message would post a reply for every backlogged message.
        `marked_late()` defers the "sorry for the delay" note to the actual
        reply rather than posting it upfront.
        """
        groups: dict[str, list[RequestContext]] = {}
        for ctx in found:
            groups.setdefault(ctx.thread_ts, []).append(ctx)

        representatives: list[RequestContext] = []
        rest: list[RequestContext] = []
        for items in groups.values():
            items.sort(key=lambda c: float(c.ts))
            if not self._peer_turn_allowed(items):
                rest.extend(items)
                continue
            representatives.append(self._with_attachments(items[-1]).marked_late())
            rest.extend(items[:-1])
        return representatives, rest

    def _peer_turn_allowed(self, items: list[RequestContext]) -> bool:
        """Applies the live path's bot-to-bot cap to one thread's backlog.

        Any human candidate starts the count over, named or not, as
        listener.from_message resets on every human thread turn; narrowing
        it to named turns would drop the human's own unnamed question along
        with the capped peer request. The peer request about to be answered
        then counts one turn. Only the representative counts: it is
        the one turn actually answered.
        """
        if self._peer_limiter is None:
            return True
        thread = items[-1].thread_ts
        if any(not c.extra.get("bot_id") for c in items):
            self._peer_limiter.reset(thread)
        if not items[-1].extra.get("bot_id"):
            return True
        return self._peer_limiter.allowed(
            thread, getattr(items[-1], "channel", "") or "",
            user=items[-1].user, bot_id=str(items[-1].extra.get("bot_id") or ""),
        )

    def _with_attachments(self, ctx: RequestContext) -> RequestContext:
        """Downloads attachments only for the representative a thread group
        actually keeps, not every candidate find_missed produced."""
        if self._attachments is None or not ctx.files:
            return ctx
        files, missed_files = self._attachments.download({"ts": ctx.ts, "files": list(ctx.files)})
        return replace(ctx, files=files, missed_files=missed_files)

    def retry_pending(self) -> list[RetryStatus]:
        """Re-checks channels whose last catch-up attempt couldn't confirm history."""
        now = self._now()
        due = [
            (ch, first, tries, since)
            for ch, (first, tries, last, since) in self._pending.items()
            if now - last >= CATCHUP_RETRY_BACKOFF[min(tries - 1, len(CATCHUP_RETRY_BACKOFF) - 1)]
        ]

        statuses: list[RetryStatus] = []
        for ch, first, _tries, since in due:
            scanned = self._scan_isolated(ch, self._retry_window(now, since))
            if scanned is None:
                self._drop_pending(ch)
                continue
            outcome, undecided = scanned
            if outcome.is_unknown or undecided:
                # Missed mentions in the readable threads are recovered now,
                # not held back until the unreadable one clears or alerts.
                found = outcome.value() if outcome.is_found else []
                representatives, _ = self._pick_representatives(found)
                stuck = now - first
                if stuck >= CATCHUP_ALERT_AFTER_SEC:
                    # Alerting itself is the caller's job; this only sets alert=True.
                    self._drop_pending(ch)
                else:
                    self._queue_retry([ch])
                if outcome.is_found:
                    cause = StuckCause.UNREADABLE_THREAD
                elif outcome.reason == _UNKNOWN_IDENTITY_REASON:
                    cause = StuckCause.UNKNOWN_IDENTITY
                else:
                    cause = StuckCause.EMPTY_HISTORY
                statuses.append(
                    RetryStatus(
                        channel=ch,
                        stuck_sec=stuck,
                        alert=stuck >= CATCHUP_ALERT_AFTER_SEC,
                        missed=tuple(representatives),
                        cause=cause,
                        unreadable_threads=undecided,
                    )
                )
                continue

            self._drop_pending(ch)
            representatives, _ = self._pick_representatives(outcome.value())
            if representatives:
                statuses.append(
                    RetryStatus(channel=ch, stuck_sec=0.0, alert=False, missed=tuple(representatives))
                )

        return statuses

    def _retry_window(self, now: float, since: float) -> float:
        floor = self._settings.catchup_window_sec
        if since <= 0:
            return floor
        return min(max(floor, now - since), self._settings.catchup_max_window_sec)

    def _queue_retry(self, channels: list[str], window: float | None = None) -> None:
        now = self._now()
        for ch in channels:
            first, tries, _last, since = self._pending.get(ch, (now, 0, now, 0.0))
            if window is not None:
                # Keeps the earliest start so a later, shorter failure cannot narrow it.
                start = now - window
                since = start if since <= 0 else min(since, start)
            self._pending[ch] = (first, tries + 1, now, since)
            self._pending_store.save(ch, first, tries + 1, now, since)

    def _drop_pending(self, channel: str) -> None:
        self._pending.pop(channel, None)
        self._pending_store.remove(channel)
