"""Engine switch state machine.

engine_state.json is a plain file, not a database — a human sometimes
opens it directly to check or roll back state.

Switching happens immediately; the bot only replies with a limit
notice until a human approves it. Changing which engine answers is a
decision about how answers get made, so a human makes it.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from ..session.manager import AUTH_FAILURE_REASON, MODEL_UNSUPPORTED_REASON, USAGE_LIMIT_REASON
from ..storage.atomic_file import file_lock, try_file_lock, write_text_atomic
from .base import usage_limit_notice


class EngineSwitcher:
    DEFAULT_PROBE_INTERVAL_SEC = 600.0
    # An auth failure clears only when a person logs in again, and the check is a
    # real request that makes one person wait on the first failure, so a limit's
    # interval would repeat that wait.
    AUTH_PROBE_INTERVAL_SEC = 3600.0
    USAGE_LIMIT = USAGE_LIMIT_REASON
    AUTH_FAILURE = AUTH_FAILURE_REASON
    MODEL_UNSUPPORTED = MODEL_UNSUPPORTED_REASON

    def __init__(self, state_path: Path,
               probe_interval_sec: float = DEFAULT_PROBE_INTERVAL_SEC,
               auth_probe_interval_sec: float = AUTH_PROBE_INTERVAL_SEC) -> None:
        self._path = state_path
        self._probe_interval_sec = probe_interval_sec
        self._auth_probe_interval_sec = auth_probe_interval_sec

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, state: Mapping[str, Any]) -> None:
        write_text_atomic(
            self._path, json.dumps(dict(state), ensure_ascii=False, indent=2) + "\n", mode=0o666,
        )

    def clear(self) -> bool:
        """True only for the caller that removed the state."""
        with file_lock(self._path):
            try:
                self._path.unlink()
            except OSError:
                return False
            return True

    def is_switched(self) -> bool:
        return bool(self.load().get("engine"))

    def is_approved(self) -> bool:
        return self.load().get("approval") == "approved"

    def begin_switch(self, detail: str, *, engine_name: str = "",
                     reason: str = USAGE_LIMIT,
                     probe_ok: bool = False, probe_detail: str = "",
                     auto_approve: bool = False) -> dict[str, Any]:
        """Switches immediately.

        With auto_approve the fallback answers from this point on. Without it
        the bot only replies with a notice until a human approves.
        """
        state = {
            "engine": engine_name,
            "reason": reason,
            "detail": detail,
            "switched_at": time.time(),
            "approval": "approved" if auto_approve else "pending",
            "last_probe_at": time.time(),
            "probe_ok": probe_ok,
            "probe_detail": probe_detail,
        }
        with file_lock(self._path):
            self.save(state)
        return state

    def approve(self) -> None:
        self._decide("approved")

    def deny(self) -> None:
        self._decide("denied")

    def _decide(self, approval: str) -> None:
        with file_lock(self._path):
            state = self.load()
            if not state:
                return
            state["approval"] = approval
            self.save(state)

    def recover(self) -> bool:
        """Primary has recovered — clears state so the next request goes back to primary."""
        return self.clear()

    def reason(self) -> str:
        return str(self.load().get("reason") or self.USAGE_LIMIT)

    def should_probe(self, now: float) -> bool:
        state = self.load()
        if not state:
            return False
        interval = (
            self._auth_probe_interval_sec
            if state.get("reason") in (self.AUTH_FAILURE, self.MODEL_UNSUPPORTED)
            else self._probe_interval_sec
        )
        last_probe_at = float(state.get("last_probe_at", 0))
        return (now - last_probe_at) > interval

    @contextlib.contextmanager
    def probe_slot(self, now: float) -> Iterator[bool]:
        """Yields True to the one caller that may check the primary now.

        The lock is held for the whole check: a check is a full turn and can
        outlast the probe interval, so a timestamp alone would let a second in.
        """
        with try_file_lock(self._path.with_name(self._path.name + ".probe")) as held:
            yield held and self.should_probe(now)

    def mark_probed(self, now: float) -> None:
        with file_lock(self._path):
            state = self.load()
            if not state:
                return
            state["last_probe_at"] = now
            self.save(state)

    def limit_reply(self) -> str:
        """What to tell a human while approval is pending or denied.

        The action differs per reason; one wording would read a cleared login as a
        limit and nobody would act.
        """
        state = self.load()
        detail = (state.get("detail") or "").strip()
        reason = state.get("reason")
        if reason not in (self.AUTH_FAILURE, self.MODEL_UNSUPPORTED):
            return usage_limit_notice(detail)
        body = ("설정된 모델을 이 계정에서 쓸 수 없어 지금은 답할 수 없어요."
                if reason == self.MODEL_UNSUPPORTED else "실행기 로그인이 풀려 지금은 답할 수 없어요.")
        if detail:
            body += f"\n\n> {detail}"
        return body
