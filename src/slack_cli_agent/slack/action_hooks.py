"""Hands button clicks whose action_id starts with `hook:` to scripts in the bot's state dir.

A button with action_id `hook:<name>` or `hook:<name>:<rest>` runs
`<state_dir>/actions/<name>` with the block_actions payload as JSON on stdin.
The script owns the reply (chat.postEphemeral, chat.update, ...). The installed
package only routes; what a click means stays with the bot that posted it.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

PREFIX = "hook:"
TIMEOUT_SEC = 20.0
_NAME = re.compile(r"^[a-z0-9_-]{1,40}$")

Runner = Callable[[list[str], str, float], None]


def _run(argv: list[str], stdin: str, timeout: float) -> None:
    done = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout, check=False)
    if done.returncode:
        log.warning("버튼 훅 실패 : %s exit=%s %s", argv[0], done.returncode, (done.stderr or "")[-300:])


def hook_name(payload: Mapping[str, Any]) -> str | None:
    """The hook a block_actions payload targets, or None when it is not a hook click."""
    if payload.get("type") != "block_actions":
        return None
    for action in payload.get("actions") or []:
        action_id = str(action.get("action_id") or "")
        if action_id.startswith(PREFIX):
            name = action_id[len(PREFIX):].split(":", 1)[0]
            return name if _NAME.match(name) else None
    return None


class ActionHooks:
    def __init__(
        self, directory: Path, *, runner: Runner = _run, background: bool = True, timeout: float = TIMEOUT_SEC
    ) -> None:
        self._dir = directory
        self._runner = runner
        self._background = background
        self._timeout = timeout

    def matches(self, payload: Mapping[str, Any]) -> bool:
        return hook_name(payload) is not None

    def handle(self, payload: Mapping[str, Any]) -> None:
        """Starts the hook script. Never raises; the socket ack has already gone out."""
        name = hook_name(payload)
        if name is None:
            return
        script = self._dir / name
        if not script.is_file():
            log.warning("버튼 훅 없음 : %s", name)
            return
        argv, stdin = [str(script)], json.dumps(payload, ensure_ascii=False)
        log.info("버튼 훅 실행 : %s user=%s", name, (payload.get("user") or {}).get("id"))

        def call() -> None:
            try:
                self._runner(argv, stdin, self._timeout)
            except (OSError, subprocess.SubprocessError):
                log.exception("버튼 훅 실행 오류 : %s", name)

        if self._background:
            threading.Thread(target=call, name=f"action-hook-{name}", daemon=True).start()
        else:
            call()


def route(
    hooks: ActionHooks | None,
    fallback: Callable[[Mapping[str, Any]], dict[str, Any] | None] | None,
) -> Callable[[Mapping[str, Any]], dict[str, Any] | None]:
    """One interactive handler: hook clicks go to `hooks`, everything else to `fallback`."""

    def handler(payload: Mapping[str, Any]) -> dict[str, Any] | None:
        if hooks is not None and hooks.matches(payload):
            hooks.handle(payload)
            return None
        return fallback(payload) if fallback is not None else None

    return handler
