"""Self-heal for blocked tool calls.

When a bot turn has a tool call a deny rule, a hook, an allowedTools gap or a
path permission refused, this opens a top-level thread in the troubleshooting
channel describing the block, then runs an owner-trust turn in that thread to
diagnose the cause, change the setting/hook/profile (or find another path),
re-run the failed call to confirm it passes, and report back.

Only blocks a successful alternative did not already cover in the same turn
are reported (BlockedToolCall.resolved). The same (tool, reason) inside the
dedup window appends an occurrence to its existing thread instead of opening a
new one, and a block that happens inside the heal turn itself is left in the
same thread, never turned into a fresh alert — both stop an alert loop.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..core.secrets import redact_outbound
from ..core.timezones import KST
from ..engine.transcript import BlockedToolCall
from ..guard.hookkit import GUARD_TAG
from ..storage.atomic_file import file_lock, write_text_atomic

log = logging.getLogger(__name__)

#: Per-bot off switch: "0" disables the feature (other values or absent: on).
OFF_ENV = "SCA_BLOCK_SELFHEAL"

#: A repeat of the same (tool, reason) within this window appends to the open
#: thread instead of alerting again.
DEDUP_WINDOW_SEC = 3600.0

#: post(channel, thread_ts, text, rich) -> parent ts, "" thread_ts for a top-level post.
Poster = Callable[[str, str, str, bool], "str | None"]


@dataclass
class HealOutcome:
    """What the owner heal turn produced: its reply text, and any blocked
    calls of its own (so they can be reported in-thread, not re-alerted)."""

    text: str
    blocked: tuple[BlockedToolCall, ...] = field(default_factory=tuple)


def summarize_input(tool_input: Mapping[str, Any], *, limit: int = 300) -> str:
    """Compact "key=value" rendering of a tool input with secrets masked.

    Each value is shortened before the whole line is capped at limit, so one
    long field cannot crowd the rest out of the summary.
    """
    parts: list[str] = []
    for key, value in tool_input.items():
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if len(text) > 120:
            text = text[:120] + "…"
        parts.append(f"{key}={text}")
    joined = redact_outbound(", ".join(parts))
    return joined if len(joined) <= limit else joined[:limit] + "…"


def heal_prompt(call: BlockedToolCall, *, permalink: str, channel_name: str) -> str:
    """The owner-turn instruction for resolving one blocked call."""
    return (
        "봇 턴에서 도구 호출이 차단됐다. 원인을 판정하고 해소한다.\n"
        f"도구 : {call.tool}\n"
        f"입력 : {summarize_input(call.tool_input)}\n"
        f"사유 : {redact_outbound(call.reason)[:1000]}\n"
        f"원 스레드 : {permalink}\n"
        f"원 채널 : {channel_name}\n\n"
        "절차 :\n"
        "1. 원인을 설정 deny rule / 훅 / allowedTools / 경로 권한 중 하나로 판정한다.\n"
        "2. 설정·훅·프로필을 고치거나 다른 경로를 확보한다.\n"
        "3. 원래 실패한 호출을 같은 형태로 다시 실행해 통과를 확인한다.\n"
        "4. 판정·조치·재실행 결과를 이 스레드에 보고한다.\n"
        "비가역 작업(삭제, 외부 발송, 비용)만 [[ASK]] 로 묻는다."
    )


def _reason_hash(reason: str) -> str:
    return hashlib.sha1(reason.strip().encode("utf-8", "replace")).hexdigest()[:10]


def _key(call: BlockedToolCall) -> str:
    return f"{call.tool}\n{_reason_hash(call.reason)}"


class BlockedToolSelfHeal:
    """Posts a blocked-tool alert and runs the heal turn in its thread.

    State (one JSON file) maps a (tool, reason) key to its open thread ts,
    first/last-seen times and occurrence count, so repeats inside the dedup
    window append instead of re-alerting.
    """

    def __init__(
        self,
        *,
        troubleshoot_channel: str,
        post: Poster,
        permalink: Callable[[str, str], str],
        channel_name: Callable[[str], str],
        heal: Callable[[str], HealOutcome | None],
        state_path: Path,
        now: Callable[[], float] = time.time,
        window_sec: float = DEDUP_WINDOW_SEC,
    ) -> None:
        self._channel = troubleshoot_channel
        self._post = post
        self._permalink = permalink
        self._channel_name = channel_name
        self._heal = heal
        self._state_path = state_path
        self._now = now
        self._window = window_sec

    def handle(
        self, blocked_calls: Sequence[BlockedToolCall], *, origin_channel: str, origin_ts: str,
    ) -> None:
        # A guard deny is intended; the heal turn would loosen the guard.
        # guard_deny_notify reports those.
        guard_marker = GUARD_TAG.split("{")[0]
        unresolved = [
            call for call in blocked_calls
            if not call.resolved and guard_marker not in call.reason
        ]
        if not self._channel or not unresolved:
            return
        groups: dict[str, list[BlockedToolCall]] = {}
        order: list[str] = []
        for call in unresolved:
            key = _key(call)
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(call)

        now = self._now()
        permalink = self._permalink(origin_channel, origin_ts)
        channel_name = self._channel_name(origin_channel)
        heals: list[tuple[BlockedToolCall, str]] = []
        # Turns finish on several threads and processes at once; without the
        # lock two of them both read "no open thread" and alert twice. The heal
        # turn runs after release so a slow one does not hold the others.
        with file_lock(self._state_path):
            state = self._load_state()
            self._prune(state, now)
            for key in order:
                calls = groups[key]
                rep = calls[0]
                entry = state.get(key)
                if (entry and entry.get("thread_ts")
                        and now - float(entry.get("last_ts", 0.0)) <= self._window):
                    entry["count"] = int(entry.get("count", 1)) + len(calls)
                    entry["last_ts"] = now
                    self._post(
                        self._channel, str(entry["thread_ts"]),
                        self._recurrence_text(rep, int(entry["count"]), now), True,
                    )
                    continue
                body = self._alert_text(rep, len(calls), origin_channel, channel_name, permalink, now)
                parent = self._post(self._channel, "", body, True)
                if not parent:
                    log.warning("차단 알림 부모 게시 실패 tool=%s", rep.tool)
                    continue
                state[key] = {"thread_ts": parent, "first_ts": now, "last_ts": now, "count": len(calls)}
                heals.append((rep, parent))
            self._save_state(state)
        for rep, parent in heals:
            self._run_heal(rep, parent, permalink, channel_name, now)

    def _run_heal(
        self, call: BlockedToolCall, thread_ts: str, permalink: str, channel_name: str, now: float,
    ) -> None:
        try:
            outcome = self._heal(heal_prompt(call, permalink=permalink, channel_name=channel_name))
        except Exception:
            log.warning("해소 턴 실행 실패 tool=%s", call.tool, exc_info=True)
            self._post(self._channel, thread_ts, "해소 턴 실행 중 오류가 발생했다.", True)
            return
        if outcome is None:
            self._post(self._channel, thread_ts, "해소 턴을 실행하지 못했다.", True)
            return
        self._post(self._channel, thread_ts, outcome.text or "(해소 턴 응답이 비어 있다)", True)
        own = [block for block in outcome.blocked if not block.resolved]
        if own:
            self._post(self._channel, thread_ts, self._heal_block_note(own), True)

    def _alert_text(
        self, call: BlockedToolCall, count: int, origin_channel: str,
        channel_name: str, permalink: str, now: float,
    ) -> str:
        lines = [
            f"접근 불가 : {call.tool}",
            f"채널 : {channel_name} ({origin_channel})",
            f"원 스레드 : {permalink or '(링크 없음)'}",
            f"입력 : {summarize_input(call.tool_input)}",
            f"사유 : {redact_outbound(call.reason)[:1000]}",
            f"발생 : {self._stamp(now)}",
        ]
        if count > 1:
            lines.append(f"이번 턴 발생 : {count}회")
        return "\n".join(lines)

    def _recurrence_text(self, call: BlockedToolCall, count: int, now: float) -> str:
        return f"같은 차단 재발 : {call.tool} · 누적 {count}회 · {self._stamp(now)}"

    def _heal_block_note(self, blocked: Sequence[BlockedToolCall]) -> str:
        names = ", ".join(sorted({block.tool for block in blocked}))
        return f"해소 턴에서도 차단 발생 : {names}. 같은 스레드에 남기고 새 알림을 만들지 않는다."

    def _stamp(self, now: float) -> str:
        return datetime.fromtimestamp(now, tz=KST).strftime("%Y-%m-%d %H:%M KST")

    def _load_state(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_state(self, state: Mapping[str, Any]) -> None:
        try:
            write_text_atomic(self._state_path, json.dumps(state, ensure_ascii=False))
        except OSError:
            log.warning("차단 알림 상태 저장 실패 path=%s", self._state_path, exc_info=True)

    def _prune(self, state: dict[str, dict[str, Any]], now: float) -> None:
        for key in [k for k, v in state.items() if now - float(v.get("last_ts", 0.0)) > self._window]:
            del state[key]
