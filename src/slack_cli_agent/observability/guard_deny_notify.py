"""Tells the admin channel when a PreToolUse guard denied a tool call.

The hook only appends to the guard jsonl; it must stay fast and offline because
a PreToolUse hook is synchronous. This notifier, run on a short timer inside the
bot, tails that file and posts each new deny. Repeats of the same
(session, guard) inside the window append to the first message's thread.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..core.secrets import redact_outbound
from ..core.timezones import KST
from ..guard.hookkit import STATE_DIR_ENV, guard_log_path
from ..storage.atomic_file import file_lock, write_text_atomic
from ..storage.json_file import read_json_mapping
from .thread_dedup import WINDOW_SEC, BlocksPoster, GroupedMessage, post_grouped, prune_groups

log = logging.getLogger(__name__)

#: "0" disables the notifier (other values or absent: on).
OFF_ENV = "SCA_GUARD_DENY_NOTIFY"
STATE_FILE = "guard_deny_notify.json"
REASON_CHARS = 400
#: Length cap for the background/goal lines taken from the plan file.
CONTEXT_CHARS = 200
#: Length cap for the denied tool input. The reason alone does not say which
#: call was refused, so whether the deny was warranted cannot be judged
#: without it. hookkit.summarize_input already cut it to 300 chars.
INPUT_CHARS = 300
#: Slack Block Kit limits: header text 150 chars, section text and context
#: elements 3000, each section field 2000.
HEADER_CHARS = 150
BLOCK_TEXT_CHARS = 3000
FIELD_CHARS = 2000
#: Room kept in a field for its label line and the code-span quotes.
FIELD_LABEL_ROOM = 50
NOTIFY_DECISIONS = frozenset({"deny", "error"})
#: A deny that only carries a plan to the main session; not a refusal anyone should read.
SILENT_RULE_IDS = frozenset({"plan_delivered"})
#: Marks a line the cap cut, so a sentence that stops mid-thought is not read
#: as the whole reason.
CUT_MARK = " …(생략)"


def _balance_backticks(text: str) -> str:
    """Drops an unmatched backtick so Slack does not render the rest as code.

    The input summary is already cut upstream at the same cap, so a line too
    short to need cutting here can still end inside a code span.
    """
    if text.count("`") % 2 == 0:
        return text
    balanced = text[: text.rfind("`")].rstrip("`")
    # Cutting at the last backtick of a fence or a leading one would discard
    # most of the line, so the backticks go instead of the text.
    if len(balanced) < len(text) // 2:
        return text.replace("`", "")
    return balanced


def clip(text: str, limit: int) -> str:
    """Cuts `text` to at most `limit` chars without ending inside a word or a code span."""
    if len(text) <= limit:
        return _balance_backticks(text)
    room = limit - len(CUT_MARK)
    head = text[:room]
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


class GuardDenyNotifier:
    def __init__(
        self,
        *,
        state_dir: Path,
        post: BlocksPoster,
        now: Callable[[], float] = time.time,
        window_sec: float = WINDOW_SEC,
        env: Mapping[str, str] | None = None,
        plan_lookup: Callable[[str], Mapping[str, Any] | None] | None = None,
    ) -> None:
        self._log_path = guard_log_path({STATE_DIR_ENV: str(state_dir)})
        self._state_path = state_dir / STATE_FILE
        self._post = post
        self._now = now
        self._window = window_sec
        self._env = os.environ if env is None else env
        self._plan_lookup = plan_lookup

    def tick(self) -> None:
        if self._env.get(OFF_ENV, "").strip() == "0" or self._log_path is None:
            return
        try:
            self._tick()
        except OSError:
            log.warning("가드 거부 알림 처리 실패", exc_info=True)

    def _tick(self) -> None:
        assert self._log_path is not None
        with file_lock(self._state_path):
            state = self._load_state()
            try:
                size = self._log_path.stat().st_size
            except OSError:
                return
            if "offset" not in state:
                # First run: skip history so old denies are not flooded out.
                self._save_state({"offset": size, "groups": {}})
                return
            offset = int(state.get("offset", 0))
            if size < offset:
                offset = 0
            if size == offset:
                if offset != state.get("offset"):
                    state["offset"] = offset
                    self._save_state(state)
                return
            with open(self._log_path, "rb") as handle:
                handle.seek(offset)
                chunk = handle.read(size - offset)
            # A partially written last line waits for the next tick.
            end = chunk.rfind(b"\n") + 1
            denies = [d for d in map(_parse, chunk[:end].splitlines()) if d]
            now = self._now()
            groups: dict[str, dict[str, Any]] = state.get("groups", {})
            prune_groups(groups, now, self._window)
            state["groups"] = groups
            state["offset"] = offset + end
            try:
                for deny in denies:
                    self._notify(deny, groups, now)
            finally:
                self._save_state(state)

    def _notify(self, deny: GuardDeny, groups: dict[str, dict[str, Any]], now: float) -> None:
        key = f"{deny.session}\n{deny.guard}"
        reason_key = _reason_key(deny.reason)
        entry = groups.get(key)
        same_reason = entry is not None and entry.get("reason") == reason_key
        post_grouped(
            groups, key, now=now, window=self._window, post=self._post,
            message=GroupedMessage(
                text=self._text(deny),
                recurrence_text=lambda count: self._recurrence_text(deny, count),
                blocks=self._blocks(deny),
                recurrence_blocks=lambda count: self._recurrence_blocks(deny, count, same_reason),
            ),
        )
        if key in groups:
            groups[key]["reason"] = reason_key

    def _text(self, deny: GuardDeny) -> str:
        """One-line fallback for notifications and search; the blocks carry the detail."""
        return f"{_label(deny)} : {clip(redact_outbound(deny.guard), HEADER_CHARS)} · {deny.tool}"

    def _blocks(self, deny: GuardDeny) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = [
            _header(f"{'⚠️' if deny.decision == 'error' else '🚫'} {_label(deny)} · {deny.guard}"),
            {"type": "section", "fields": [
                _field("도구", deny.tool),
                _field("시각", deny.time or self._stamp()),
                _field("세션", deny.session or "(없음)", code=bool(deny.session)),
            ]},
            *self._input_blocks(deny),
            _reason_block(deny.reason),
        ]
        context = self._context_elements(deny.session)
        if context:
            blocks.append({"type": "context", "elements": context})
        return blocks

    def _recurrence_blocks(self, deny: GuardDeny, count: int, same_reason: bool) -> list[dict[str, Any]]:
        line = f"🔁 재발 {count}회 · {deny.tool} · {deny.time or self._stamp()}"
        blocks: list[dict[str, Any]] = [
            {"type": "context", "elements": [_mrkdwn(_escape(line))]},
            *self._input_blocks(deny),
        ]
        if not same_reason:
            blocks.append(_reason_block(deny.reason))
        return blocks

    def _input_blocks(self, deny: GuardDeny) -> list[dict[str, Any]]:
        """The refused call itself. Without it the notice says a guard fired
        but not on what, so the reader cannot tell a needed deny from a
        false one."""
        if not deny.input_summary:
            return []
        return [_code_block(clip(redact_outbound(deny.input_summary), INPUT_CHARS))]

    def _context_elements(self, session: str) -> list[dict[str, str]]:
        """The deny reason alone doesn't say what the turn was doing, so the
        plan file of the same session supplies the request it came from and
        what the turn was to produce."""
        plan = self._plan(session)
        if plan is None:
            return []
        elements = []
        for label, value in (("배경", _intent(plan)), ("목표", _goal(plan))):
            if value:
                elements.append(_mrkdwn(f"*{label}* {_escape(clip(redact_outbound(value), CONTEXT_CHARS))}"))
        return elements

    def _plan(self, session: str) -> Mapping[str, Any] | None:
        if not session or self._plan_lookup is None:
            return None
        try:
            plan = self._plan_lookup(session)
        except Exception:  # a missing plan must not drop the deny notice
            log.warning("가드 거부 알림 계획 조회 실패", exc_info=True)
            return None
        return plan if isinstance(plan, Mapping) else None

    def _recurrence_text(self, deny: GuardDeny, count: int) -> str:
        return f"같은 가드 재발 : {clip(redact_outbound(deny.guard), HEADER_CHARS)} · {deny.tool} · 누적 {count}회"

    def _stamp(self) -> str:
        return datetime.fromtimestamp(self._now(), tz=KST).strftime("%Y-%m-%d %H:%M KST")

    def _load_state(self) -> dict[str, Any]:
        return read_json_mapping(self._state_path)

    def _save_state(self, state: Mapping[str, Any]) -> None:
        write_text_atomic(self._state_path, json.dumps(state, ensure_ascii=False))


def _label(deny: GuardDeny) -> str:
    return "가드 오류(통과됨)" if deny.decision == "error" else "가드 거부"


def _reason_key(reason: str) -> str:
    return hashlib.sha256(reason.encode("utf-8")).hexdigest()[:16]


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


def _field(label: str, value: str, *, code: bool = False) -> dict[str, str]:
    shown = clip(redact_outbound(value), FIELD_CHARS - FIELD_LABEL_ROOM)
    body = f"`{shown.replace(chr(96), '')}`" if code else _escape(shown)
    return _mrkdwn(f"*{label}*\n{body}")


def _code_block(text: str) -> dict[str, Any]:
    return {
        "type": "rich_text",
        "elements": [{"type": "rich_text_preformatted", "elements": [{"type": "text", "text": text}]}],
    }


_FIRST_SENTENCE = re.compile(r"^(?:(.+?[.!?。])(?=\s|$)|([^\n]+)(?=\n))", re.DOTALL)


def _reason_block(reason: str) -> dict[str, Any]:
    """Reason as mrkdwn with the first sentence bold, so the point reads first."""
    text = clip(redact_outbound(reason), REASON_CHARS)
    match = _FIRST_SENTENCE.match(text)
    head = (match.group(1) or match.group(2)) if match else ""
    if head and "*" not in head and "`" not in head:
        body = f"*{_escape(head)}*{_escape(text[len(head):])}"
    else:
        body = _escape(text)
    return {"type": "section", "text": _mrkdwn(f"*사유*\n{body}")}


def _intent(plan: Mapping[str, Any]) -> str:
    return _text_of(plan.get("intent"))


def _goal(plan: Mapping[str, Any]) -> str:
    """done_when first: it states the finish condition. Falls back to the
    output items, then to the ack line shown to the asker."""
    output = plan.get("output")
    items = output.get("items") if isinstance(output, Mapping) else None
    for value in (plan.get("done_when"), items, plan.get("ack")):
        text = _text_of(value)
        if text:
            return text
    return ""


def _text_of(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        return ", ".join(part for part in (_text_of(item) for item in value) if part)
    return ""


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
    )
