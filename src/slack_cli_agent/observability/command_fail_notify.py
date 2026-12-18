"""Tells the admin channel when a command keeps failing for the same reason.

A tool call that fails once is usually fixed on the next line, so one failure
stays quiet. The same (tool, reason) twice or more inside one turn is posted.
Guard denials are left to guard_deny_notify. The window and thread rules are
the ones in thread_dedup.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ..core.secrets import redact_outbound
from ..engine.transcript import FailedToolCall
from ..guard.hookkit import GUARD_TAG
from ..storage.atomic_file import file_lock, write_text_atomic
from ..storage.json_file import read_json_mapping
from .thread_dedup import WINDOW_SEC, GroupedMessage, Poster, post_grouped, prune_groups

log = logging.getLogger(__name__)

#: "0" disables the notifier (other values or absent: on).
OFF_ENV = "SCA_CMD_FAIL_NOTIFY"
STATE_FILE = "command_fail_notify.json"
MIN_REPEATS = 2
REASON_CHARS = 400
INPUT_CHARS = 300
KEY_CHARS = 160

_GUARD_MARKER = GUARD_TAG.split("{")[0]
# Order matters: temp paths and timestamps go before the generic number rules.
_VOLATILE = (
    (re.compile(r"(?:/private)?/(?:tmp|var/folders)/\S*"), "<tmp>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<time>"),
    (re.compile(r"\b\d{1,2}:\d{2}:\d{2}(?:\.\d+)?\b"), "<time>"),
    (re.compile(r"\b[0-9a-f]{7,64}\b"), "<hash>"),
    (re.compile(r"\bline \d+", re.IGNORECASE), "line <n>"),
    (re.compile(r":\d+(?::\d+)?(?=[:\s]|$)"), ":<n>"),
)


def reason_key(reason: str) -> str:
    """Same-reason key: volatile values erased, then cut to a fixed length."""
    text = reason
    for pattern, repl in _VOLATILE:
        text = pattern.sub(repl, text)
    return " ".join(text.split())[:KEY_CHARS]


def input_brief(tool_input: Mapping[str, Any]) -> str:
    for field in ("command", "file_path", "path", "url", "pattern", "query"):
        value = tool_input.get(field)
        if isinstance(value, str) and value:
            return value
    return json.dumps(dict(tool_input), ensure_ascii=False, default=str) if tool_input else ""


class CommandFailNotifier:
    def __init__(
        self,
        *,
        state_dir: Path,
        post: Poster,
        now: Callable[[], float] = time.time,
        window_sec: float = WINDOW_SEC,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._state_path = state_dir / STATE_FILE
        self._post = post
        self._now = now
        self._window = window_sec
        self._env = os.environ if env is None else env

    @property
    def enabled(self) -> bool:
        return self._env.get(OFF_ENV, "").strip() != "0"

    def handle(
        self, failures: Sequence[FailedToolCall], *, channel: str, thread_ts: str, turn_id: str,
    ) -> None:
        if not self.enabled:
            return
        groups: dict[str, list[FailedToolCall]] = {}
        for call in failures:
            if _GUARD_MARKER in call.reason:
                continue
            groups.setdefault(f"{call.tool}\n{reason_key(call.reason)}", []).append(call)
        repeated = {k: v for k, v in groups.items() if len(v) >= MIN_REPEATS}
        if not repeated:
            return
        try:
            self._notify(repeated, channel=channel, thread_ts=thread_ts, turn_id=turn_id)
        except OSError:
            log.warning("명령 반복 실패 알림 처리 실패", exc_info=True)

    def _notify(
        self, repeated: Mapping[str, list[FailedToolCall]], *, channel: str, thread_ts: str, turn_id: str,
    ) -> None:
        with file_lock(self._state_path):
            state = self._load_state()
            groups: dict[str, dict[str, Any]] = state.get("groups", {})
            now = self._now()
            prune_groups(groups, now, self._window)
            state["groups"] = groups
            try:
                for key, calls in repeated.items():
                    last = calls[-1]
                    count = len(calls)

                    def recurrence(total: int, c: FailedToolCall = last, n: int = count) -> str:
                        return self._recurrence_text(c, n, total, turn_id)

                    post_grouped(
                        groups, key, now=now, window=self._window, post=self._post,
                        message=GroupedMessage(
                            text=self._text(last, count, channel, thread_ts, turn_id),
                            recurrence_text=recurrence,
                        ),
                        add=count,
                    )
            finally:
                write_text_atomic(self._state_path, json.dumps(state, ensure_ascii=False))

    @staticmethod
    def _text(call: FailedToolCall, count: int, channel: str, thread_ts: str, turn_id: str) -> str:
        return "\n".join([
            f"같은 이유로 명령 반복 실패 : {call.tool} {count}회",
            f"사유 : {redact_outbound(call.reason)[:REASON_CHARS]}",
            f"입력 : {redact_outbound(input_brief(call.tool_input))[:INPUT_CHARS]}",
            f"채널 : {channel or '(없음)'} · 스레드 : {thread_ts or '(없음)'}",
            f"턴 : {turn_id or '(없음)'}",
        ])

    @staticmethod
    def _recurrence_text(call: FailedToolCall, count: int, total: int, turn_id: str) -> str:
        return (
            f"같은 실패 재발 : {call.tool} · 이번 턴 {count}회 · 누적 {total}회 · 턴 {turn_id or '(없음)'}\n"
            f"사유 : {redact_outbound(call.reason)[:REASON_CHARS]}"
        )

    def _load_state(self) -> dict[str, Any]:
        return read_json_mapping(self._state_path)
