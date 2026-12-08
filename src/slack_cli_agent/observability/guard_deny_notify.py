"""Tells the admin channel when a PreToolUse guard denied a tool call.

The hook only appends to the guard jsonl; it must stay fast and offline because
a PreToolUse hook is synchronous. This notifier, run on a short timer inside the
bot, tails that file and posts each new deny. Repeats of the same
(session, guard) inside the window append to the first message's thread.
"""

from __future__ import annotations

import json
import logging
import os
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

log = logging.getLogger(__name__)

#: "0" disables the notifier (other values or absent: on).
OFF_ENV = "SCA_GUARD_DENY_NOTIFY"
STATE_FILE = "guard_deny_notify.json"
WINDOW_SEC = 600.0
REASON_CHARS = 400
NOTIFY_DECISIONS = frozenset({"deny", "error"})

#: post(thread_ts, text) -> ts of the posted message; "" thread_ts is top-level.
#: Returns "" or None when the message only reached a place without threads.
Poster = Callable[[str, str], "str | None"]


@dataclass(frozen=True)
class GuardDeny:
    session: str
    guard: str
    tool: str
    decision: str
    reason: str
    time: str


class GuardDenyNotifier:
    def __init__(
        self,
        *,
        state_dir: Path,
        post: Poster,
        now: Callable[[], float] = time.time,
        window_sec: float = WINDOW_SEC,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._log_path = guard_log_path({STATE_DIR_ENV: str(state_dir)})
        self._state_path = state_dir / STATE_FILE
        self._post = post
        self._now = now
        self._window = window_sec
        self._env = os.environ if env is None else env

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
            for key in [k for k, v in groups.items() if now - float(v.get("last_ts", 0.0)) > self._window]:
                del groups[key]
            state["groups"] = groups
            state["offset"] = offset + end
            try:
                for deny in denies:
                    self._notify(deny, groups, now)
            finally:
                self._save_state(state)

    def _notify(self, deny: GuardDeny, groups: dict[str, dict[str, Any]], now: float) -> None:
        key = f"{deny.session}\n{deny.guard}"
        entry = groups.get(key)
        if entry and now - float(entry.get("last_ts", 0.0)) <= self._window:
            entry["count"] = int(entry.get("count", 1)) + 1
            entry["last_ts"] = now
            thread = str(entry.get("thread_ts", ""))
            self._post(thread, self._recurrence_text(deny, int(entry["count"])))
            return
        ts = self._post("", self._text(deny))
        groups[key] = {"thread_ts": ts or "", "first_ts": now, "last_ts": now, "count": 1}

    def _text(self, deny: GuardDeny) -> str:
        label = "가드 오류(통과됨)" if deny.decision == "error" else "가드 거부"
        return "\n".join([
            f"{label} : {deny.guard}",
            f"도구 : {deny.tool}",
            f"사유 : {redact_outbound(deny.reason)[:REASON_CHARS]}",
            f"시각 : {deny.time or self._stamp()}",
            f"세션 : {deny.session or '(없음)'}",
        ])

    def _recurrence_text(self, deny: GuardDeny, count: int) -> str:
        return (
            f"같은 가드 재발 : {deny.guard} · {deny.tool} · 누적 {count}회 · "
            f"{deny.time or self._stamp()}\n사유 : {redact_outbound(deny.reason)[:REASON_CHARS]}"
        )

    def _stamp(self) -> str:
        return datetime.fromtimestamp(self._now(), tz=KST).strftime("%Y-%m-%d %H:%M KST")

    def _load_state(self) -> dict[str, Any]:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_state(self, state: Mapping[str, Any]) -> None:
        write_text_atomic(self._state_path, json.dumps(state, ensure_ascii=False))


def _parse(line: bytes) -> GuardDeny | None:
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    if not isinstance(rec, dict) or rec.get("decision") not in NOTIFY_DECISIONS:
        return None
    return GuardDeny(
        session=str(rec.get("session") or ""),
        guard=str(rec.get("guard") or ""),
        tool=str(rec.get("tool") or ""),
        decision=str(rec["decision"]),
        reason=str(rec.get("reason") or ""),
        time=str(rec.get("time") or ""),
    )
