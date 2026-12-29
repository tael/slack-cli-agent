"""Auto-resume: a turn that leaves work behind queues a synthetic turn in the same thread.

For the owner and for a trusted delegate bot. The synthetic turn's text is fixed. Nothing the
model wrote reaches it, because it runs with the sender's authority.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from ..auth.principal import TrustLevel
from ..config.settings import RuntimeSettings
from ..engine.turn_progress import TurnProgress
from ..guard.pending_ledger import left_hit
from ..jobs.claim import current_fence
from ..jobs.ports import DailyCapReachedError, LeaseLostError
from ..observability.audit import IncidentKind
from .audit_execution_path import execution_path_fields
from .context import ABSORBED_FIELD, AUTO_RESUME_KEY, WATCH_FOLLOWUP_KEY, RequestContext
from .jsonl import jsonl_lines
from .markers import is_closing_reply, is_deferral_reply, take_ask_tag, take_continue_tag
from .timeout_answer import FirstAttempt, timeout_answer

log = logging.getLogger(__name__)

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ON = "on"

TRIGGER_CONTINUE_TAG = "continue_tag"
TRIGGER_DEFERRAL = "deferral"
TRIGGER_UNFINISHED = "unfinished"
TRIGGER_TIMEOUT = "timeout"
TRIGGER_BUDGET_LEDGER = "budget_ledger"
TRIGGER_INTERACTIVE_INCOMPLETE = "interactive_incomplete"

CONTINUE_TEXT = "직전 턴이 남긴 일을 이어서 끝낸다. 새 지시가 스레드에 있으면 그것을 따른다."
UNFINISHED_TEXT = (
    "직전 답이 끝나지 않은 일을 남겼다. 그 일을 이어서 끝낸다. 새 지시가 스레드에 있으면 그것을 따른다. "
    "이미 한 일은 다시 하지 않는다. 승인이나 사람의 입력이 있어야 진행되면 무엇이 필요한지 적고 "
    "맨 끝 줄에 [[ASK]] 를 붙인다. 시간이 지나야 확인되는 일은 [[WATCH]] 로 등록한다."
)
TIMEOUT_TEXT = (
    "직전 턴이 시간 상한으로 끊겼다. 어디까지 됐는지 먼저 확인하고 남은 것만 한다. "
    "이미 한 일은 다시 하지 않는다."
)

TRIGGER_TEXTS = {TRIGGER_TIMEOUT: TIMEOUT_TEXT, TRIGGER_UNFINISHED: UNFINISHED_TEXT}

DECISION_QUEUED = "queued"

DAY_SEC = 86400
MICROS = 1_000_000
BUDGET_PRESSURE_RULES = frozenset({"timeout_clamp", "timeout_over_budget"})
GUARD_LOG_TAIL_BYTES = 262144


#: An answer that opens by reporting itself still in progress.
_IN_PROGRESS_RE = re.compile(r"(?:\s|<@\w+>|[*_>#])*(?:아직\s*)?진행\s*중임")


def reports_unfinished(text: str) -> bool:
    """Whether the reply says its own work is not done, by its opening or by a list of what is left."""
    return _IN_PROGRESS_RE.match(text) is not None or left_hit(text) is not None


@dataclass(frozen=True)
class ResumeSignal:
    continue_tag: bool = False
    asked: bool = False
    deferred: bool = False
    unfinished: bool = False


def take_resume_signal(body: str) -> tuple[str, ResumeSignal]:
    """Strips `[[CONTINUE]]` and reports it with whether the same answer asks the owner."""
    clean, had_tag = take_continue_tag(body)
    return clean, ResumeSignal(
        continue_tag=had_tag, asked=take_ask_tag(clean)[1], deferred=is_deferral_reply(clean),
        unfinished=reports_unfinished(clean),
    )


class TimeoutOutcome(NamedTuple):
    resumed: bool
    answered: bool


@dataclass(frozen=True)
class ResumeLimits:
    max_continuations: int = 2
    budget_sec: float = 5400
    daily_cap: int = 10


NOTICE_QUEUED = "남은 작업을 자동으로 이어서 진행함 ({n}/{cap})."
NOTICE_CHAIN_SPENT = "자동 이어받기 {cap}회를 모두 사용함. 봇을 멘션해 '계속'이라고 보내면 이어서 진행함."
NOTICE_DEFERRAL_CAUSE = " 남은 원인 : 마지막 답이 일을 다음 턴으로 미룬 채 끝났음."
NOTICE_REFUSED = "남은 작업이 자동으로 이어지지 않음. 재요청 필요. 사유 : {cause}"
#: Refusals after which nothing else picks the work up.
REFUSAL_CAUSES = {
    "delegated": "이 위임은 이어받기 대상이 아님",
    "budget_exhausted": "이어받기 시간 상한 초과",
    "daily_cap": "하루 이어받기 횟수 상한 도달",
    "chain_limit": "감시 후속 턴은 이어받기 대상이 아님",
}
# A direct message needs no mention to reach the bot.
NOTICE_CHAIN_SPENT_DM = "자동 이어받기 {cap}회를 모두 사용함. '계속'이라고 보내면 이어서 진행함."


@dataclass(frozen=True)
class EarlierAttempt:
    """The attempt a new-session retry replaced: where its progress is written and how long it ran."""

    engine: str
    session_id: str
    workdir: Any
    seconds: int

    @classmethod
    def of(cls, turn: ResumeTurn, elapsed_sec: float = 0.0) -> EarlierAttempt:
        """The failed first attempt of `turn`, before a retry replaces its response."""
        response = turn.response
        limit = getattr(response.failure_detail, "timeout_sec", None)
        seconds = limit if response.failure_reason == "timeout" and limit else round(response.elapsed or 0.0)
        return cls(
            engine=response.engine, session_id=response.session_id or turn.decision.session_id or "",
            workdir=getattr(turn.request, "workdir", None), seconds=int(max(seconds, elapsed_sec)),
        )


class ResumeTurn(Protocol):
    ctx: RequestContext
    start: float
    response: Any
    decision: Any
    request: Any
    principal: Any
    auto_resume_audit: dict[str, Any]


def resume_done(ctx: RequestContext) -> int:
    """How many resumes the chain this turn belongs to has already queued."""
    return int(((ctx.extra or {}).get(AUTO_RESUME_KEY) or {}).get("n") or 0)


def continuation_block(principal: Any, ctx: RequestContext, max_continuations: int) -> str:
    """Why this turn can never queue a follow-up; empty when it can."""
    if not principal.standing_delegate:
        if principal.delegated:
            # Its ledger row names the origin ts, so the synthetic ts would lose the authority.
            return "delegated"
        if principal.trust is not TrustLevel.OWNER or ctx.from_bot:
            return "not_owner"
    if (ctx.extra or {}).get(WATCH_FOLLOWUP_KEY) or resume_done(ctx) >= max_continuations:
        return "chain_limit"
    return ""


def is_synthetic_request(ctx: RequestContext) -> bool:
    """A request whose ts is no Slack message."""
    extra = getattr(ctx, "extra", None) or {}
    return bool(extra.get(WATCH_FOLLOWUP_KEY) or extra.get(AUTO_RESUME_KEY))


def reaction_ts(ctx: RequestContext) -> str:
    """The message a turn's reaction belongs on: a resumed turn marks the origin, not its own ts."""
    step = (getattr(ctx, "extra", None) or {}).get(AUTO_RESUME_KEY)
    return str(step.get("origin_ts") or ctx.ts) if step else ctx.ts


def absorbed_targets(ctx: RequestContext) -> list[str]:
    """Reaction targets of the messages a resumed chain took over from collapsed requests."""
    step = (getattr(ctx, "extra", None) or {}).get(AUTO_RESUME_KEY) or {}
    return [str(ts) for ts in step.get(ABSORBED_FIELD) or []]


def next_step_ts(ctx: RequestContext) -> str:
    """The ts the resume step queued after this turn gets, the same formula the verdict uses."""
    step = (getattr(ctx, "extra", None) or {}).get(AUTO_RESUME_KEY) or {}
    return synthetic_ts(str(step.get("origin_ts") or ctx.ts), int(step.get("n") or 0) + 1)


def audit_fields(ctx: RequestContext) -> dict[str, Any]:
    """Request-row fields of a resumed turn; empty for every other turn."""
    step = (ctx.extra or {}).get(AUTO_RESUME_KEY)
    if not step:
        return {}
    return {"auto_resume_n": step.get("n"), "auto_resume_origin_ts": step.get("origin_ts")}


def synthetic_ts(origin_ts: str, n: int) -> str:
    """Slack-ts shaped, unique per (origin, step) and later than the origin by n microseconds.

    Later than the origin so the pre-send recheck, which reads messages newer than the turn's
    ts, never takes the origin message for a late addendum.
    """
    seconds, _, micros = origin_ts.partition(".")
    total = int(seconds) * MICROS + int(micros[:6].ljust(6, "0")) + n
    return f"{total // MICROS}.{total % MICROS:06d}"


def budget_pressure(log_path: Path | None, session_id: str, since: float) -> bool:
    """Whether a turn-budget guard clamped or refused a call of this session since `since`."""
    if log_path is None or not session_id:
        return False
    try:
        with log_path.open("rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(handle.tell() - GUARD_LOG_TAIL_BYTES, 0))
            lines = jsonl_lines(handle.read().decode("utf-8", "replace"))
    except OSError:
        return False
    for line in lines:
        try:
            row = json.loads(line)
            at = datetime.strptime(row["time"], "%Y-%m-%dT%H:%M:%S%z").timestamp()
        except (ValueError, KeyError, TypeError):
            continue
        if row.get("session") == session_id and row.get("rule_id") in BUDGET_PRESSURE_RULES and at >= since:
            return True
    return False


@dataclass(frozen=True)
class _Verdict:
    trigger: str
    skip_reason: str
    n: int
    origin_ts: str
    since_origin_sec: float
    text: str


def _trigger(principal: Any, signal: ResumeSignal) -> str:
    if signal.continue_tag:
        return TRIGGER_CONTINUE_TAG
    if signal.deferred:
        return TRIGGER_DEFERRAL
    # The Stop hook holds an owner turn to its open items; a delegated turn has only this.
    return TRIGGER_UNFINISHED if signal.unfinished and principal.standing_delegate else ""


class ResumePlan:
    """What a turn decided before posting; `commit` acts on it once the answer is up."""

    def __init__(self, notice: str = "", commit: Callable[[bool, bool], bool] | None = None) -> None:
        self.notice = notice
        self._commit = commit

    def with_notice(self, body: str) -> str:
        return f"{body.rstrip()}\n\n> {self.notice}" if self.notice else body

    def commit(self, posted: bool, watching: bool) -> bool:
        """True when a resume turn was queued."""
        return self._commit(posted, watching) if self._commit is not None else False


class AutoResume:
    def __init__(
        self, *, mode: str, audit: Any, queue: Any, limits: ResumeLimits, now: Callable[[], float],
        max_attempts: int = 0, guard_log: Path | None = None,
        progress: Callable[[str, str, Path | None, float], TurnProgress | None] | None = None,
    ) -> None:
        self._mode = mode if mode in (MODE_SHADOW, MODE_ON) else MODE_OFF
        self._audit = audit
        self._queue = queue
        self._limits = limits
        self._now = now
        self._max_attempts = max_attempts
        self._guard_log = guard_log
        self._progress = progress
        self._reserved: dict[tuple[str, str, float], _Verdict] = {}
        self._first_attempts: dict[tuple[str, str, float], EarlierAttempt] = {}

    @classmethod
    def disabled(cls) -> AutoResume:
        return cls(mode=MODE_OFF, audit=None, queue=None, limits=ResumeLimits(), now=lambda: 0.0)

    def plan(self, turn: ResumeTurn, signal: ResumeSignal, closing: bool, watch_tagged: bool = False) -> ResumePlan:
        """The turn's resume plan; a failure leaves the turn with no resume."""
        try:
            return self._plan(turn, signal, closing, watch_tagged)
        except Exception as exc:  # an optional feature must not fail the turn
            log.warning("자동 이어받기 실패", exc_info=True)
            self._record_failure(turn, exc)
            return ResumePlan()

    def _plan(self, turn: ResumeTurn, signal: ResumeSignal, closing: bool, watch_tagged: bool) -> ResumePlan:
        if self._mode == MODE_OFF:
            return ResumePlan()
        trigger = _trigger(turn.principal, signal)
        verdict = self._judge(turn, trigger, asked=signal.asked, closing=closing) if trigger else None
        # A tagged watch may still fail to register, so the resume is decided at commit; the notice
        # promises nothing until then.
        notice = self._notice(verdict) if self._mode == MODE_ON and verdict and not watch_tagged else ""

        def commit(posted: bool, watching: bool) -> bool:
            # The answer is already up here, so a failure must not reach the turn.
            try:
                if verdict is None:
                    verdict_now = self._shadow_verdict(turn, signal, closing, watching)
                elif watching and not verdict.skip_reason:
                    # The watch follows the work up; a resume turn would end on the done mark and hide it.
                    verdict_now = replace(verdict, skip_reason="watching")
                else:
                    verdict_now = verdict
                return verdict_now is not None and posted and self._act(turn, verdict_now) == DECISION_QUEUED
            except Exception as exc:
                log.warning("자동 이어받기 실패", exc_info=True)
                self._record_failure(turn, exc)
                return False

        return ResumePlan(notice, commit)

    def on_timeout(self, turn: ResumeTurn, post: Callable[[str], Any]) -> TimeoutOutcome:
        """A turn that ended on its time limit after the retry; `post` puts the answer in the thread.

        `resumed` is True when a resume was queued, so the caller must not mark the origin message
        failed. `answered` is True when `post` returned a receipt. The resume is queued before the
        answer goes up, so the notice only promises what exists.
        """
        if turn.response.failure_reason != "timeout":
            return TimeoutOutcome(False, False)
        key = self._reservation_key(turn)
        if self.lease_lost():
            # Another worker owns the job now: its own timeout handling speaks for it.
            return TimeoutOutcome(key in self._reserved, False)
        # The reservation stays until the caller has recorded the turn: if recording fails, the
        # queued resume goes on and the origin must be settled as resumed (see `take_reservation`).
        verdict = self._reserved.get(key)
        queued = verdict is not None
        if verdict is None:
            verdict = self._timeout_verdict(turn)
            queued = verdict is not None and self._act_safely(turn, verdict) == DECISION_QUEUED
            if queued and verdict is not None:
                self._reserved[key] = verdict
        announce = verdict is not None and self._mode == MODE_ON and (queued or bool(verdict.skip_reason))
        answered = False
        if self.lease_lost():  # the claim can go while the resume is queued
            return TimeoutOutcome(queued, False)
        try:
            answered = post(timeout_answer(
                getattr(turn.response.failure_detail, "timeout_sec", None), self._turn_progress(turn),
                self._notice(verdict, direct=turn.ctx.is_direct_message) if announce and verdict is not None else "",
                self._first_attempt(turn),
            )) is not None
        except Exception:
            log.warning("시간 상한 안내 게시 실패", exc_info=True)
        return TimeoutOutcome(queued, answered)

    def note_first_attempt(self, turn: ResumeTurn, elapsed_sec: float = 0.0) -> None:
        """Keeps what the failed first attempt ran for, since the retry replaces the turn's response."""
        # A retry that succeeds never reaches `on_timeout`, so old entries are dropped here.
        stale = self._now() - DAY_SEC
        self._first_attempts = {k: v for k, v in self._first_attempts.items() if k[2] >= stale}
        try:
            self._first_attempts[self._reservation_key(turn)] = EarlierAttempt.of(turn, elapsed_sec)
        except Exception:
            log.warning("첫 시도 기록 실패", exc_info=True)

    def lease_lost(self) -> bool:
        """True when the job running this turn was taken over, so it must not retry, queue or post."""
        fence = current_fence()
        if fence is None:
            return False
        try:
            return not self._queue.holds_lease(fence)
        except Exception:
            log.warning("점유 확인 실패", exc_info=True)
            return False

    def take_reservation(self, ctx: RequestContext, start: float | None = None) -> bool:
        """Drops the reservations a turn made and says whether any was queued.

        With `start`, only that attempt's entries go, so a stale worker cannot clear a newer one's.

        For a turn that failed after reserving but before `on_timeout` took the verdict: the
        queued resume goes on, so the caller must settle the origin as resumed, not as failed.
        """
        def mine(key: tuple[str, str, float]) -> bool:
            return key[:2] == (ctx.channel, ctx.ts) and (start is None or key[2] == start)

        for first in [k for k in self._first_attempts if mine(k)]:
            del self._first_attempts[first]
        keys = [key for key in self._reserved if mine(key)]
        for key in keys:
            del self._reserved[key]
        return bool(keys)

    def reserve_timeout_resume(self, turn: ResumeTurn) -> bool:
        """Queues the resume of a timed-out turn at the moment its retry is decided.

        True when queued, so the retry is redundant; `on_timeout` then reuses this verdict instead of
        judging again, which would see the thread this resume itself made busy. False leaves the retry to run.
        """
        if self._mode != MODE_ON or turn.response.failure_reason != "timeout" or self.lease_lost():
            return False
        verdict = self._queued_next_step(turn)
        if verdict is None:
            verdict = self._timeout_verdict(turn)
            if verdict is None or verdict.skip_reason or self._act_safely(turn, verdict) != DECISION_QUEUED:
                return False
        self._reserved[self._reservation_key(turn)] = verdict
        return True

    @staticmethod
    def _reservation_key(turn: ResumeTurn) -> tuple[str, str, float]:
        """The start time keeps a rerun of the same message from taking an earlier attempt's reservation."""
        return turn.ctx.channel, turn.ctx.ts, turn.start

    def _act_safely(self, turn: ResumeTurn, verdict: _Verdict) -> str:
        try:
            return self._act(turn, verdict)
        except Exception as exc:  # an optional feature must not change how the turn ends
            log.warning("자동 이어받기 실패", exc_info=True)
            self._record_failure(turn, exc)
            return ""

    def _queued_next_step(self, turn: ResumeTurn) -> _Verdict | None:
        """The verdict of a next step this chain already has in the queue, as when the origin turn was rerun."""
        try:
            verdict = self._judge(turn, TRIGGER_TIMEOUT, asked=False, closing=False)
            ts = synthetic_ts(verdict.origin_ts, verdict.n)
            if self._queue.has_unfinished(turn.ctx.channel, ts):
                return replace(verdict, skip_reason="")
        except Exception:
            log.warning("자동 이어받기 선적재 조회 실패", exc_info=True)
        return None

    def _timeout_verdict(self, turn: ResumeTurn) -> _Verdict | None:
        if self._mode == MODE_OFF:
            return None
        try:
            return self._judge(turn, TRIGGER_TIMEOUT, asked=False, closing=False)
        except Exception as exc:
            log.warning("자동 이어받기 실패", exc_info=True)
            self._record_failure(turn, exc)
            return None

    def _first_attempt(self, turn: ResumeTurn) -> FirstAttempt | None:
        earlier = self._first_attempts.pop(self._reservation_key(turn), None)
        if earlier is None:
            return None
        progress = None
        if self._progress is not None and earlier.session_id:
            try:
                progress = self._progress(earlier.engine, earlier.session_id, earlier.workdir, turn.start)
            except Exception:
                log.warning("첫 시도의 진행 조회 실패", exc_info=True)
        return FirstAttempt(earlier.seconds, progress)

    def _turn_progress(self, turn: ResumeTurn) -> TurnProgress | None:
        session = turn.response.session_id or turn.decision.session_id or ""
        if self._progress is None or not session:
            return None
        try:
            return self._progress(
                turn.response.engine, session, getattr(turn.request, "workdir", None), turn.start,
            )
        except Exception:
            log.warning("끊긴 턴의 진행 조회 실패", exc_info=True)
            return None

    def _record_failure(self, turn: ResumeTurn, exc: Exception) -> None:
        name = type(exc).__name__[:80]
        # Commit runs after the request row is written, so the incident row carries the error too.
        turn.auto_resume_audit = {"auto_resume_error": name}
        try:
            self._audit.record(
                IncidentKind.AUTO_RESUME.value, channel=turn.ctx.channel, thread_ts=turn.ctx.thread_ts,
                decision="error", error=name,
            )
        except Exception:
            log.warning("자동 이어받기 실패 기록 실패", exc_info=True)

    def can_continue(self, principal: Any, ctx: RequestContext, start: float | None = None, body: str = "") -> bool:
        """Whether a [[CONTINUE]] on this turn would be queued: the same verdict `_judge` reaches."""
        if self._mode != MODE_ON:
            return False
        asked = take_ask_tag(body)[1]
        since = self._since_origin(ctx, start)
        return not self._block_reason(principal, ctx, since, asked=asked, closing=is_closing_reply(body))

    def _notice(self, verdict: _Verdict, *, direct: bool = False) -> str:
        cap = self._limits.max_continuations
        if not verdict.skip_reason:
            return NOTICE_QUEUED.format(n=verdict.n, cap=cap)
        if verdict.skip_reason == "chain_limit" and verdict.n > cap:
            spent = (NOTICE_CHAIN_SPENT_DM if direct else NOTICE_CHAIN_SPENT).format(cap=cap)
            return spent + NOTICE_DEFERRAL_CAUSE if verdict.trigger == TRIGGER_DEFERRAL else spent
        cause = REFUSAL_CAUSES.get(verdict.skip_reason)
        return NOTICE_REFUSED.format(cause=cause) if cause else ""

    def _shadow_verdict(
        self, turn: ResumeTurn, signal: ResumeSignal, closing: bool, watching: bool,
    ) -> _Verdict | None:
        if self._mode != MODE_SHADOW:
            return None
        incomplete = execution_path_fields(turn.request.interactive_session, turn.response.raw or {})
        if incomplete.get("interactive_incomplete"):
            return self._judge(turn, TRIGGER_INTERACTIVE_INCOMPLETE, asked=signal.asked, closing=closing)
        pressured = budget_pressure(self._guard_log, turn.decision.session_id, turn.start)
        if pressured and not watching:
            return self._judge(turn, TRIGGER_BUDGET_LEDGER, asked=signal.asked, closing=closing)
        return None

    def _judge(self, turn: ResumeTurn, trigger: str, *, asked: bool, closing: bool) -> _Verdict:
        ctx = turn.ctx
        step = (ctx.extra or {}).get(AUTO_RESUME_KEY) or {}
        done = resume_done(ctx)
        origin_ts = str(step.get("origin_ts") or ctx.ts)
        since = self._since_origin(ctx, turn.start)
        reason = self._skip_reason(turn, since, asked=asked, closing=closing)
        text = TRIGGER_TEXTS.get(trigger, CONTINUE_TEXT)
        return _Verdict(trigger, reason, done + 1, origin_ts, since, text)

    def _skip_reason(self, turn: ResumeTurn, since: float, *, asked: bool, closing: bool) -> str:
        return self._block_reason(turn.principal, turn.ctx, since, asked=asked, closing=closing)

    def _since_origin(self, ctx: RequestContext, start: float | None) -> float:
        step = (ctx.extra or {}).get(AUTO_RESUME_KEY) or {}
        origin_start = float(step.get("origin_start") or start or self._now())
        return max(self._now() - origin_start, 0.0)

    def _block_reason(self, principal: Any, ctx: RequestContext, since: float, *, asked: bool, closing: bool) -> str:
        if blocked := continuation_block(principal, ctx, self._limits.max_continuations):
            return blocked
        if asked:
            return "ask"
        if closing:
            return "closing"
        return self._capacity_block(ctx, since)

    def _capacity_block(self, ctx: RequestContext, since: float) -> str:
        if since > self._limits.budget_sec:
            return "budget_exhausted"
        if self._queued_today() >= self._limits.daily_cap:
            return "daily_cap"
        return "thread_busy" if self._thread_busy(ctx) else ""

    def _queued_today(self) -> int:
        now = self._now()
        try:
            found = self._audit.rows_between(now - DAY_SEC, now + 1, IncidentKind.AUTO_RESUME.value)
        except Exception:
            log.warning("자동 이어받기 일일 횟수 조회 실패", exc_info=True)
            return self._limits.daily_cap
        return sum(1 for row in found if row.get("decision") == DECISION_QUEUED)

    def _thread_busy(self, ctx: RequestContext) -> bool:
        try:
            return bool(self._queue.blocked_on_thread(ctx.thread_ts, ctx.ts))
        except Exception:
            log.warning("자동 이어받기 스레드 조회 실패", exc_info=True)
            return True

    def _act(self, turn: ResumeTurn, verdict: _Verdict) -> str:
        ctx = turn.ctx
        fields: dict[str, Any] = {
            "trigger": verdict.trigger, "n": verdict.n, "origin_ts": verdict.origin_ts,
            "since_origin_sec": round(verdict.since_origin_sec, 1),
        }
        if verdict.skip_reason:
            decision, fields["skip_reason"] = "skipped", verdict.skip_reason
        elif self._mode == MODE_SHADOW:
            decision = "shadow"
        else:
            decision, reason, ts = self._enqueue(turn, verdict)
            fields["followup_ts"] = ts
            if reason:
                fields["skip_reason"] = reason
        try:
            self._audit.record(
                IncidentKind.AUTO_RESUME.value, channel=ctx.channel, thread_ts=ctx.thread_ts,
                decision=decision, **fields,
            )
        except Exception as exc:  # the resume is already queued; losing its row must not undo it
            log.warning("자동 이어받기 감사 기록 실패", exc_info=True)
            turn.auto_resume_audit = {"auto_resume_error": type(exc).__name__[:80]}
        return decision

    def _enqueue(self, turn: ResumeTurn, verdict: _Verdict) -> tuple[str, str, str]:
        ctx = turn.ctx
        step = (ctx.extra or {}).get(AUTO_RESUME_KEY) or {}
        origin_start = float(step.get("origin_start") or turn.start)
        ts = synthetic_ts(verdict.origin_ts, verdict.n)
        resumed = RequestContext(
            channel=ctx.channel, user=ctx.user, ts=ts, thread_ts=ctx.thread_ts, text=verdict.text,
            is_direct_message=ctx.is_direct_message, from_bot=ctx.from_bot, bot_id=ctx.bot_id,
            extra={AUTO_RESUME_KEY: {"n": verdict.n, "origin_ts": verdict.origin_ts, "origin_start": origin_start}},
        )
        fence = current_fence()
        fenced = {} if fence is None else {"fence": fence}
        try:
            queued = self._queue.enqueue(
                resumed, max_attempts=self._max_attempts, daily_cap=self._limits.daily_cap, **fenced,
            )
        except DailyCapReachedError:
            return "skipped", "daily_cap", ts
        except LeaseLostError:
            log.warning("점유를 잃은 작업이라 자동 이어받기를 등록하지 않았다 : %s %s", ctx.channel, ctx.ts)
            return "skipped", "lease_lost", ts
        except Exception:
            log.exception("자동 이어받기 등록 실패 : %s %s", ctx.channel, ctx.ts)
            return "skipped", "enqueue_error", ts
        return (DECISION_QUEUED, "", ts) if queued else ("skipped", "duplicate", ts)


def build_auto_resume(
    settings: RuntimeSettings, audit: Any, queue: Any, state_dir: Path | None,
    progress: Callable[[str, str, Path | None, float], TurnProgress | None] | None = None,
) -> AutoResume:
    from ..guard.hookkit import STATE_DIR_ENV, guard_log_path

    limits = ResumeLimits(
        max_continuations=settings.auto_resume_max_continuations,
        budget_sec=settings.auto_resume_budget_sec, daily_cap=settings.auto_resume_daily_cap,
    )
    return AutoResume(
        mode=settings.auto_resume, audit=audit, queue=queue, limits=limits, now=time.time,
        max_attempts=settings.job_max_attempts,
        guard_log=guard_log_path({STATE_DIR_ENV: str(state_dir)}) if state_dir else None, progress=progress,
    )
