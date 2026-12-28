"""Tells the admin channel once a day which PreToolUse guards denied tool calls.

The hook only appends to the guard jsonl; it must stay fast and offline because
a PreToolUse hook is synchronous. This notifier, run on a short timer inside the
bot, tails that file and only accumulates per-day counts. The first tick at or
after the send time on a later KST date posts one summary per past day that had
denies. The last sent date is persisted so a restart cannot repeat a summary.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from datetime import time as dtime
from pathlib import Path
from typing import Any

from ..core.secrets import redact_outbound
from ..core.timezones import KST
from ..guard.hookkit import STATE_DIR_ENV, guard_log_path
from ..storage.atomic_file import file_lock, write_text_atomic
from ..storage.json_file import read_json_mapping
from .thread_dedup import BlocksPoster

log = logging.getLogger(__name__)

#: "0" disables the notifier, summary included (other values or absent: on).
OFF_ENV = "SCA_GUARD_DENY_NOTIFY"
#: "HH:MM" KST time of day the previous day's summary goes out.
SEND_AT_ENV = "SCA_GUARD_DENY_SUMMARY_AT"
DEFAULT_SEND_AT = dtime(9, 0)
STATE_FILE = "guard_deny_notify.json"
REASON_CHARS = 400
#: Slack Block Kit limits: header text 150 chars, section text 3000, 50 blocks.
HEADER_CHARS = 150
BLOCK_TEXT_CHARS = 3000
#: Guards listed in one summary; the rest are folded into a count line.
MAX_GUARDS_SHOWN = 10
#: Bound on stored session ids per guard so the state file cannot grow without limit.
MAX_SESSIONS_KEPT = 1000
#: Distinct deny reasons stored per guard; later ones only add to the total.
MAX_REASONS_KEPT = 20
#: Elapsed seconds and token values vary between otherwise identical reasons.
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
#: Days kept in the state file when sends keep failing to clear them.
MAX_DAYS_KEPT = 14
NOTIFY_DECISIONS = frozenset({"deny", "error"})
#: A deny that only carries a plan to the main session; not a refusal anyone should read.
SILENT_RULE_IDS = frozenset({"plan_delivered", "plan_dropped_late"})
#: Marks a line the cap cut, so a sentence that stops mid-thought is not read
#: as the whole reason.
CUT_MARK = " …(생략)"


def _balance_backticks(text: str) -> str:
    """Drops an unmatched backtick so Slack does not render the rest as code."""
    if text.count("`") % 2 == 0:
        return text
    balanced = text[: text.rfind("`")].rstrip("`")
    # Cutting at the last backtick of a fence or a leading one would discard
    # most of the line, so the backticks go instead of the text.
    if len(balanced) < len(text) // 2:
        return text.replace("`", "")
    return balanced


_ZWJ = "\u200d"


def _continues_cluster(char: str) -> bool:
    """True when `char` attaches to the character before it in one grapheme cluster."""
    code = ord(char)
    return (
        unicodedata.combining(char) != 0
        or char == _ZWJ
        or 0x1160 <= code <= 0x11FF
        or 0xD7B0 <= code <= 0xD7FF
        or code in (0xFE0E, 0xFE0F)
        or 0x1F3FB <= code <= 0x1F3FF
    )


def _safe_cut(text: str, cut: int) -> int:
    """Moves `cut` left until the slice `text[:cut]` does not end inside a grapheme cluster."""
    while 0 < cut < len(text) and (
        _continues_cluster(text[cut]) or text[cut - 1] == _ZWJ
    ):
        cut -= 1
    return cut


def clip(text: str, limit: int) -> str:
    """Cuts `text` to at most `limit` chars without ending inside a word or a code span."""
    if len(text) <= limit:
        return _balance_backticks(text)
    room = limit - len(CUT_MARK)
    head = text[: _safe_cut(text, room)]
    boundary = max(head.rfind(" "), head.rfind("\n"))
    # A cut far before the cap would throw away readable text, so a line with no
    # break near the end keeps the hard slice.
    if boundary >= room // 2:
        head = head[:boundary]
    return _balance_backticks(head).rstrip() + CUT_MARK


@dataclass(frozen=True)
class GuardDeny:
    session: str
    guard: str
    tool: str
    decision: str
    reason: str
    time: str
    input_summary: str = ""
    rule_id: str = ""


class GuardDenyNotifier:
    def __init__(
        self,
        *,
        state_dir: Path,
        post: BlocksPoster,
        now: Callable[[], float] = time.time,
        env: Mapping[str, str] | None = None,
        send_at: dtime | None = None,
    ) -> None:
        self._log_path = guard_log_path({STATE_DIR_ENV: str(state_dir)})
        self._state_path = state_dir / STATE_FILE
        self._post = post
        self._now = now
        self._env = os.environ if env is None else env
        self._send_at = send_at or _parse_send_at(self._env.get(SEND_AT_ENV, ""))

    def tick(self) -> None:
        if self._env.get(OFF_ENV, "").strip() == "0" or self._log_path is None:
            return
        try:
            self._tick()
        except OSError:
            log.warning("가드 거부 알림 처리 실패", exc_info=True)

    def _tick(self) -> None:
        with file_lock(self._state_path):
            state = self._load_state()
            now = datetime.fromtimestamp(self._now(), tz=KST)
            before = json.dumps(state, sort_keys=True)
            self._collect(state, now.date().isoformat())
            self._flush(state, now)
            if state and json.dumps(state, sort_keys=True) != before:
                self._save_state(state)

    def _collect(self, state: dict[str, Any], today: str) -> None:
        """Appends the new log lines to today's tally; nothing is posted here."""
        assert self._log_path is not None
        try:
            size = self._log_path.stat().st_size
        except OSError:
            return
        if "offset" not in state:
            # First run: skip history so old denies are not counted into today.
            state["offset"] = size
            state.setdefault("days", {})
            return
        offset = int(state.get("offset", 0))
        if size < offset:
            offset = 0
        if size > offset:
            with open(self._log_path, "rb") as handle:
                handle.seek(offset)
                chunk = handle.read(size - offset)
            # A partially written last line waits for the next tick.
            end = chunk.rfind(b"\n") + 1
            denies = [d for d in map(_parse, chunk[:end].splitlines()) if d]
            offset += end
            days: dict[str, Any] = state.setdefault("days", {})
            for deny in denies:
                _add(days.setdefault(today, {}), deny)
        state["offset"] = offset

    def _flush(self, state: dict[str, Any], now: datetime) -> None:
        days: dict[str, Any] = state.get("days", {})
        today = now.date().isoformat()
        for stale in sorted(days)[:-MAX_DAYS_KEPT]:
            del days[stale]
        if now.timetz().replace(tzinfo=None) < self._send_at:
            return
        last_sent = str(state.get("last_sent", ""))
        for day in sorted(d for d in days if d < today):
            tally = days.pop(day)
            if day <= last_sent or not tally:
                continue
            # Recorded before posting: a crash then loses one summary instead
            # of repeating it after restart.
            state["last_sent"] = day
            self._save_state(state)
            self._post("", *self._summary(day, tally))

    def _summary(self, day: str, tally: Mapping[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        guards: dict[str, Any] = tally.get("guards", {})
        total = sum(int(g.get("count", 0)) for g in guards.values())
        sessions = {s for g in guards.values() for s in g.get("sessions", [])}
        ranked = sorted(guards.items(), key=lambda item: (-int(item[1].get("count", 0)), item[0]))
        overview = f"거부 {total}건 · 가드 {len(guards)}종 · 세션 {len(sessions)}개"
        text = f"가드 거부 일일 요약 {day} : {overview}"
        blocks: list[dict[str, Any]] = [
            _header(f"📋 가드 거부 일일 요약 · {day}"),
            {"type": "section", "text": _mrkdwn(f"*{day} (KST)*\n{overview}")},
        ]
        for name, guard in ranked[:MAX_GUARDS_SHOWN]:
            errors = int(guard.get("errors", 0))
            head = f"*{_escape(clip(redact_outbound(name or '(이름 없음)'), HEADER_CHARS))}*"
            head += f" · {int(guard.get('count', 0))}건 · 세션 {len(guard.get('sessions', []))}개"
            if errors:
                head += f" · 오류(통과됨) {errors}건"
            top, top_count = _top_reason(guard)
            body = f"{head}\n{_escape(clip(redact_outbound(top), REASON_CHARS))}"
            others = int(guard.get("count", 0)) - top_count
            if top_count and others > 0:
                body += f"\n이 사유 {top_count}건 · 그 외 사유 {others}건"
                body += _rule_counts(guard)
            blocks.append({"type": "section", "text": _mrkdwn(body)})
        if len(ranked) > MAX_GUARDS_SHOWN:
            rest = sum(int(g.get("count", 0)) for _, g in ranked[MAX_GUARDS_SHOWN:])
            blocks.append({"type": "context", "elements": [
                _mrkdwn(f"외 {len(ranked) - MAX_GUARDS_SHOWN}종 · {rest}건"),
            ]})
        return text, blocks

    def _load_state(self) -> dict[str, Any]:
        return read_json_mapping(self._state_path)

    def _save_state(self, state: Mapping[str, Any]) -> None:
        write_text_atomic(self._state_path, json.dumps(state, ensure_ascii=False))


def _parse_send_at(raw: str) -> dtime:
    try:
        hour, minute = raw.strip().split(":")
        return dtime(int(hour), int(minute))
    except ValueError:
        return DEFAULT_SEND_AT


def _add(tally: dict[str, Any], deny: GuardDeny) -> None:
    guard = tally.setdefault("guards", {}).setdefault(
        deny.guard, {"count": 0, "errors": 0, "sessions": []},
    )
    _add_reason(guard, deny.reason, deny.rule_id)
    guard["count"] += 1
    if deny.decision == "error":
        guard["errors"] += 1
    if deny.session and deny.session not in guard["sessions"] and len(guard["sessions"]) < MAX_SESSIONS_KEPT:
        guard["sessions"].append(deny.session)


def _reason_key(reason: str, rule_id: str = "") -> str:
    """The rule id when the guard logged one, so a reworded reason stays one entry."""
    if rule_id:
        return f"rule:{rule_id}"
    return hashlib.sha256(_NUMBER.sub("0", reason).encode("utf-8", "replace")).hexdigest()[:16]


def _add_reason(guard: dict[str, Any], reason: str, rule_id: str = "") -> None:
    reasons: dict[str, Any] = guard.setdefault("reasons", {})
    # The older state format holds only the first reason, as a string.
    legacy = str(guard.pop("reason", ""))
    if legacy:
        reasons[_reason_key(legacy)] = {"count": 1, "text": legacy}
    if not reason and not rule_id:
        return
    key = _reason_key(reason, rule_id)
    if key in reasons:
        reasons[key]["count"] += 1
    elif len(reasons) < MAX_REASONS_KEPT:
        reasons[key] = {"count": 1, "text": reason[:REASON_CHARS * 2]}


def _top_reason(guard: Mapping[str, Any]) -> tuple[str, int]:
    """Most frequent reason and its count; the count is 0 for the older format."""
    reasons = guard.get("reasons")
    if not reasons:
        return str(guard.get("reason", "")), 0
    top = max(reasons.values(), key=lambda r: int(r["count"]))
    return str(top["text"]), int(top["count"])


def _rule_counts(guard: Mapping[str, Any]) -> str:
    """A line with the count of each logged rule id, or "" when none was logged."""
    counts = {
        key.removeprefix("rule:"): int(entry["count"])
        for key, entry in guard.get("reasons", {}).items() if key.startswith("rule:")
    }
    if not counts:
        return ""
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return "\n규칙별 : " + " · ".join(f"{_escape(redact_outbound(rule))} {count}건" for rule, count in ranked)


def _escape(text: str) -> str:
    """Slack mrkdwn control characters; everything else is shown as written."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _mrkdwn(text: str) -> dict[str, str]:
    return {"type": "mrkdwn", "text": clip(text, BLOCK_TEXT_CHARS)}


def _header(text: str) -> dict[str, Any]:
    return {
        "type": "header",
        "text": {"type": "plain_text", "text": clip(redact_outbound(text), HEADER_CHARS), "emoji": True},
    }


def _parse(line: bytes) -> GuardDeny | None:
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    if not isinstance(rec, dict) or rec.get("decision") not in NOTIFY_DECISIONS:
        return None
    if rec.get("rule_id") in SILENT_RULE_IDS:
        return None
    return GuardDeny(
        session=str(rec.get("session") or ""),
        guard=str(rec.get("guard") or ""),
        tool=str(rec.get("tool") or ""),
        decision=str(rec["decision"]),
        reason=str(rec.get("reason") or ""),
        time=str(rec.get("time") or ""),
        input_summary=str(rec.get("input_summary") or ""),
        rule_id=str(rec.get("rule_id") or ""),
    )
