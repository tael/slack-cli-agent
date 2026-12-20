"""Posts the planner's ack once if the answer is still unfinished after T seconds.

The trigger is observed elapsed time, not the planner's predicted type. The
post and the stop flag share one lock, so an ack can never land after the
final answer. Failures never reach the request; they end up in the outcome.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Any

from ..storage.atomic_file import write_text_atomic
from .ack_claims import CLOSED_OWNER, STATE_POSTED, WORKER_OWNER, RequestClaim

log = logging.getLogger(__name__)

ACK_LIMIT = 300
STALE_SLACK_SEC = 1.0
#: guard/plan_start's optional ``work`` field. This value means the request has
#: no lookup, write or send in it (an acknowledgement, an agreement, a
#: greeting), so the ack is skipped and the turn posts one answer only.
NO_WORK = "none"
#: ``AckOutcome.source`` of an ack the ingress process posted from its own haiku call.
HAIKU_SOURCE = "haiku"
#: How long the worker waits for a claimant that has the claim but has not written its record yet.
CLAIM_WAIT_SEC = 2.0


def ack_record_path(plan_file: Path) -> Path:
    """`<transcript>.plan.json` -> `<transcript>.plan.ack.json`."""
    return plan_file.with_name(plan_file.name.removesuffix(".json") + ".ack.json")


@dataclass(frozen=True)
class AckOutcome:
    posted: bool
    posted_at: float | None = None
    latency_sec: float | None = None
    reason: str = ""
    source: str = ""
    #: Seconds from the user's message to the post; unlike ``latency_sec`` it does not
    #: depend on when processing began.
    user_latency_sec: float | None = None

    def audit_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {"ack_posted": self.posted}
        if self.posted:
            # A haiku ack can land before processing starts, so this measure would go negative.
            if self.source != HAIKU_SOURCE:
                fields["ack_latency_sec"] = self.latency_sec
            if self.user_latency_sec is not None:
                fields["ack_user_latency_sec"] = self.user_latency_sec
            fields["ack_source"] = self.source
        else:
            fields["ack_skip_reason"] = self.reason
        return fields

    def record(self) -> dict[str, Any]:
        return {
            "posted": self.posted, "posted_at": self.posted_at,
            "latency_sec": self.latency_sec, "reason_if_not": self.reason,
            "source": self.source,
        }


def read_plan(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def prestart_plan(result: dict[str, Any] | None) -> dict[str, Any] | None:
    """The fields judge_plan reads, from a finished prestart result; None while it runs or failed."""
    if result is None or result.get("status") != "ok":
        return None
    plan = result.get("plan")
    if not isinstance(plan, dict):
        return None
    return {
        "status": "ok", "ack": plan.get("ack"), "work": plan.get("work"), "finished_at": result.get("finished_at"),
    }


#: The planner has no tools, so an ack that denies a named product's existence or ownership
#: is a guess stated as fact.
_DENIAL_RE = re.compile(r"(제품|서비스|모델|회사|앱|이름)[은는이가]?\s*(아니|아닌|없|존재하지)")
#: Posted in place of such an ack, so the user still gets a first message.
NEUTRAL_ACK = "요청에 적힌 이름이 무엇인지 먼저 확인할게요"
#: A first message cannot know what the turn will turn out to be able to do, so a sentence
#: claiming inability or a permission limit is dropped from the ack.
_CAPABILITY_DENIAL_RE = re.compile(
    r"수\s*없(어|습|다|음|는)|불가(능|해|하|합|입|예)|못\s*(해|하|합|드)|권한\s*(밖|이\s*없)"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
#: Posted when every sentence of the ack was such a claim.
NEUTRAL_WORK_ACK = "요청 내용을 확인하고 진행할게요"


def _drop_capability_denials(ack: str) -> str:
    kept = [s for s in _SENTENCE_SPLIT_RE.split(ack.strip()) if s and not _CAPABILITY_DENIAL_RE.search(s)]
    return " ".join(kept) if kept else NEUTRAL_WORK_ACK


#: (Korean name, English name) of external systems an ack may only name when the turn has them.
_EXTERNAL_SYSTEMS = (
    ("노션", "Notion"),
    ("지라", "Jira"),
    ("컨플루언스", "Confluence"),
    ("쉐어포인트", "SharePoint"),
    ("아사나", "Asana"),
    ("리니어", "Linear"),
)
_JOSA = r"(?:으로는|으로|에서|에는|에도|까지|부터|이나|이랑|와|과|을|를|은|는|이|가|의|도|에|랑|로)?"
_STRAY_COMMA_RE = re.compile(r"\s*,(?:\s*,)+")


def _drop_unavailable_systems(ack: str, sources: Sequence[str]) -> str:
    """Remove external system names the turn's sources do not include."""
    haystack = " ".join(sources).lower()
    original = ack
    for korean, english in _EXTERNAL_SYSTEMS:
        if korean in haystack or english.lower() in haystack:
            continue
        ack = re.sub(rf"(?:{korean}|{english}){_JOSA}", "", ack, flags=re.IGNORECASE)
    if ack == original:
        return ack
    ack = _STRAY_COMMA_RE.sub(",", ack)
    ack = re.sub(r"^[\s,]+|\s*,(?=\s*(?:[.!?]|$))", "", ack)
    ack = re.sub(r"\s{2,}", " ", ack)
    return ack.strip()


def judge_plan(
    plan: dict[str, Any] | None, *, start: float, sources: Sequence[str] = (),
) -> tuple[str, str]:
    """(ack text, "") when postable, else ("", reason)."""
    if plan is None:
        return "", "no_plan_file"
    stamp = plan.get("finished_at") or plan.get("started_at")
    if isinstance(stamp, (int, float)) and stamp < start - STALE_SLACK_SEC:
        return "", "stale"
    status = str(plan.get("status") or "unknown")
    if status == "pending":
        return "", "plan_pending"
    if status != "ok":
        return "", f"plan_not_ok:{status}"
    if str(plan.get("work") or "").strip() == NO_WORK:
        return "", "no_work"
    ack = plan.get("ack")
    if not isinstance(ack, str) or not ack.strip():
        return "", "no_ack"
    return clean_ack(ack, sources), ""


def clean_ack(ack: str, sources: Sequence[str] = ()) -> str:
    """The postable form of an ack written before any lookup ran."""
    if _DENIAL_RE.search(ack):
        return NEUTRAL_ACK
    text = _drop_capability_denials(ack)
    if text != NEUTRAL_WORK_ACK:
        text = _drop_unavailable_systems(text, sources) or NEUTRAL_WORK_ACK
    return text[:ACK_LIMIT]


#: Line prefix the main model writes its ack under (prompt MAIN_ACK_NOTE).
ACK_PREFIX = "ACK:"


def strip_leading_ack(body: str) -> str:
    """`body` without its first line when that line is the main model's ack.

    A body that is only the ack keeps the sentence, so a turn never ends ok with nothing to post.
    """
    head, sep, rest = body.partition("\n")
    if not head.startswith(ACK_PREFIX):
        return body
    remainder = rest.lstrip("\n")
    return remainder if sep and remainder.strip() else head.removeprefix(ACK_PREFIX).strip()


def _epoch(stamp: object) -> float | None:
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return None


def _first_block(row: dict[str, Any]) -> dict[str, Any] | None:
    content = (row.get("message") or {}).get("content")
    if not isinstance(content, list):
        return None
    for block in content:
        if isinstance(block, dict) and block.get("type") in ("text", "tool_use"):
            return block
    return None


def read_main_ack(path: Path, offset: int, start: float) -> tuple[str | None, bool]:
    """(ack sentence, decided) from the transcript bytes after `offset`.

    Claude Code writes the text line of a message only once the whole message is done, so a
    line whose message stopped for a tool call is an ack written before any tool ran. Its
    first text or tool_use block decides the turn; the rows before `start` belong to an
    earlier turn of a resumed session.
    """
    try:
        with path.open("rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return None, False
    for raw in data.split(b"\n"):
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("type") != "assistant":
            continue
        at = _epoch(row.get("timestamp"))
        if at is None or at < start - STALE_SLACK_SEC:
            continue
        block = _first_block(row)
        if block is None:
            continue
        text = str(block.get("text") or "").strip() if block.get("type") == "text" else ""
        stop = (row.get("message") or {}).get("stop_reason")
        if text.startswith(ACK_PREFIX) and "\n" not in text and stop == "tool_use":
            return text.removeprefix(ACK_PREFIX).strip() or None, True
        return None, True
    return None, False


def _ts_of(result: object) -> tuple[str, ...]:
    """The posted message ts from whatever ``post`` returned (receipt, ts, list)."""
    if result is None:
        return ()
    message_ts = getattr(result, "message_ts", None)
    if message_ts is not None:
        return tuple(str(t) for t in message_ts if t)
    if isinstance(result, str):
        return (result,) if result else ()
    if isinstance(result, (list, tuple)):
        return tuple(str(t) for t in result if t)
    return ()


@dataclass(frozen=True)
class AckFiles:
    """Lookups of the files besides the plan file that an ack can come from; None leaves a source out."""

    #: The session transcript, where the main model's `ACK:` line is.
    transcript: Callable[[], Path | None] | None = None
    #: The planner prestart result the bot writes before the engine has started.
    prestart: Callable[[], Path | None] | None = None


class IntakeAck:
    """Context manager entered beside the engine call; one per request."""

    def __init__(
        self,
        *,
        resolve_plan: Callable[[], Path | None],
        post: Callable[[str], object],
        after_sec: float,
        start: float,
        now: Callable[[], float] = time.time,
        poll_sec: float = 1.0,
        alive: Callable[[], bool | None] | None = None,
        sources: Sequence[str] = (),
        files: AckFiles | None = None,
        claims: RequestClaim | None = None,
        origin_at: float | None = None,
    ) -> None:
        self._sources = tuple(sources)
        files = files or AckFiles()
        # The bot's own planner result: ready before the engine starts, unlike the hook-written plan file.
        self._resolve_prestart = files.prestart
        # None keeps this watcher the only poster; set, the first to claim the request posts.
        self._claims = claims
        self._origin_at = origin_at
        self._resolve_plan = resolve_plan
        # The main model's `ACK:` line; None leaves the plan as the only source.
        self._resolve_transcript = files.transcript
        self._transcript_offsets: dict[Path, int] = {}
        self._main_decided = files.transcript is None
        # The asker can delete the question mid-turn, leaving the ack alone in the channel
        # with its parent gone. ``alive`` is checked right before the ack posts; only a
        # definite deletion (False) skips, an unknown (None) still posts.
        self._alive = alive
        #: ts of each message the ack put up, so a later origin_deleted can
        #: take it back (see ``retract``).
        self.posted_ts: tuple[str, ...] = ()
        self._post = post
        self._after = after_sec
        self._start = start
        self._now = now
        self._poll = poll_sec
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._posted: AckOutcome | None = None
        self.outcome = AckOutcome(posted=False, reason="not_finished")

    def __enter__(self) -> IntakeAck:
        if self._claims is not None and self._adopt(self._claims.read()):
            return self
        transcript = self._safe_call(self._resolve_transcript)
        if transcript is not None:
            try:
                self._transcript_offsets[transcript] = transcript.stat().st_size
            except OSError:
                self._transcript_offsets[transcript] = 0
        self._thread = threading.Thread(target=self._run, name="intake-ack", daemon=True)
        self._thread.start()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None,
    ) -> None:
        with self._lock:
            self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        with self._lock:
            self._close_claim()
        try:
            self._finish()
        except Exception:  # the ack record must not fail the request
            log.warning("ack 기록 실패", exc_info=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            remaining = self._start + self._after - self._now()
            if remaining > 0:
                self._stop.wait(min(remaining, self._poll))
                continue
            main = self._main_ack()
            if main and self._try_post(main, source="main"):
                return
            text, _ = self._judge()
            if text and self._try_post(text, source="plan"):
                return
            self._stop.wait(self._poll)

    def _judge(self) -> tuple[str, str]:
        """(ack, "") or ("", reason), from the settled plan file, else the prestart result once the planner is done."""
        text, reason = judge_plan(read_plan(self._safe_resolve()), start=self._start, sources=self._sources)
        if text or reason == "no_work":
            return text, reason
        plan = prestart_plan(read_plan(self._safe_call(self._resolve_prestart)))
        if plan is None:
            return text, reason
        return judge_plan(plan, start=self._start, sources=self._sources)

    def _main_ack(self) -> str:
        if self._main_decided:
            return ""
        path = self._safe_call(self._resolve_transcript)
        if path is None:
            return ""
        # A retry on a new session writes a file that did not exist at enter: read it all.
        sentence, decided = read_main_ack(path, self._transcript_offsets.get(path, 0), self._start)
        self._main_decided = decided
        return clean_ack(sentence, self._sources) if sentence else ""

    def _safe_resolve(self) -> Path | None:
        return self._safe_call(self._resolve_plan)

    @staticmethod
    def _safe_call(resolve: Callable[[], Path | None] | None) -> Path | None:
        if resolve is None:
            return None
        try:
            return resolve()
        except Exception:  # noqa: BLE001 -- path lookup is best effort
            return None

    def _try_post(self, text: str, *, source: str) -> bool:
        with self._lock:
            if self._stop.is_set():
                return False
            if self._origin_gone():
                self._posted = AckOutcome(posted=False, reason="origin_deleted")
                return True
            if self._claims is not None and not self._claims.claim(WORKER_OWNER):
                self._adopt_claimed()
                return True
            posted_at = self._now()
            try:
                result = self._post(text)
            except Exception as exc:  # a failed ack must not fail the request
                log.warning("ack 게시 실패", exc_info=True)
                reason = f"post_failed:{type(exc).__name__}"
                self._posted = AckOutcome(posted=False, reason=reason)
                if self._claims is not None:
                    self._claims.record_failed(owner=WORKER_OWNER, reason=reason)
                return True
            self.posted_ts = _ts_of(result)
            self._posted = self._outcome(posted_at, source)
            if self._claims is not None:
                self._claims.record_posted(
                    owner=WORKER_OWNER, source=source, posted_at=posted_at, message_ts=self.posted_ts,
                )
            return True

    def _outcome(self, posted_at: float, source: str) -> AckOutcome:
        return AckOutcome(
            posted=True, posted_at=posted_at, latency_sec=round(posted_at - self._start, 3), source=source,
            user_latency_sec=None if self._origin_at is None else round(posted_at - self._origin_at, 3),
        )

    def _adopt(self, record: dict[str, Any]) -> bool:
        """Takes over an ack another claimant already posted; False when the record has none."""
        if record.get("state") != STATE_POSTED:
            return False
        posted_at = record.get("posted_at")
        self.posted_ts = tuple(str(t) for t in record.get("message_ts") or () if t)
        self._posted = self._outcome(
            float(posted_at) if isinstance(posted_at, (int, float)) else self._now(),
            str(record.get("source") or ""),
        )
        self._stop.set()
        return True

    def _adopt_claimed(self) -> None:
        """The claim is taken: adopt the claimant's ack, or post none when it ended without one."""
        assert self._claims is not None
        if not self._adopt(self._claims.wait_posted(CLAIM_WAIT_SEC) or {}) and self._posted is None:
            self._posted = AckOutcome(posted=False, reason="claimed_without_post")

    def _close_claim(self) -> None:
        """Takes the claim of a request that ends with no ack, so none lands after the answer."""
        if self._claims is None or (self._posted is not None and self._posted.reason != "origin_deleted"):
            return
        if not self._claims.claim(CLOSED_OWNER):
            self._adopt_claimed()

    def _origin_gone(self) -> bool:
        if self._alive is None:
            return False
        try:
            return self._alive() is False
        except Exception:  # an unknown stays unknown, the ack still posts
            log.warning("ack 전 물음 생존 확인 실패", exc_info=True)
            return False

    def retract(self, delete: Callable[[str], object]) -> int:
        """Deletes the ack messages already posted; returns how many went.

        Called when the question turned out deleted at answer time: the
        answer is withheld, and an ack left behind is a reply with no
        question. A failed delete is logged, never raised.
        """
        with self._lock:
            self._stop.set()
            targets, self.posted_ts = self.posted_ts, ()
        gone = 0
        for ts in targets:
            try:
                delete(ts)
                gone += 1
            except Exception:  # cleanup must not fail the request
                log.warning("ack 회수 실패 ts=%s", ts, exc_info=True)
        return gone

    def _finish(self) -> None:
        path = self._safe_resolve()
        if self._posted is not None:
            self.outcome = self._posted
        else:
            _, reason = self._judge()
            if not reason:
                reason = (
                    "answer_before_threshold" if self._now() - self._start < self._after
                    else "answer_before_post"
                )
            self.outcome = AckOutcome(posted=False, reason=reason)
        if path is not None:
            target = ack_record_path(path)
            write_text_atomic(target, json.dumps(self.outcome.record(), ensure_ascii=False), mode=0o666, parents=False)
