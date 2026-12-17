"""An engine process started before its prompt is ready, and the hand-over of that prompt.

The pipeline starts the process once the system prompt, session and tools are
decided, while the slow lookups that make up the user prompt are still running.
The runner takes the process back at the engine call and uses it only when the
command and environment it would have built now are the ones it was started
with; any other case runs the usual way.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import logging
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ..guard.finish_review import KNOWLEDGE_FILE_ENV
from .stream_json import StreamJsonRun

if TYPE_CHECKING:
    from .base import Engine, EngineRequest

log = logging.getLogger(__name__)


@runtime_checkable
class WarmGate(Protocol):
    """What the pipeline asks before spending work on an early start (ClaudeEngine, and FallbackEngine over it)."""

    def can_warm(self, request: EngineRequest) -> bool: ...


@runtime_checkable
class WarmCapable(WarmGate, Protocol):
    """An engine that can be started ahead of its prompt (ClaudeEngine with the stream_json and prewarm options)."""

    def warm_form(self, cmd: list[str], request: EngineRequest) -> list[str] | None: ...

    def result_is_final(self, stdout: str) -> bool: ...


def engine_can_warm(engine: Engine, request: EngineRequest) -> bool:
    return isinstance(engine, WarmGate) and engine.can_warm(request)


def warm_form_of(engine: Engine, cmd: list[str], request: EngineRequest) -> list[str] | None:
    return engine.warm_form(cmd, request) if isinstance(engine, WarmCapable) else None

def warm_executor(
    warm: WarmTurn, engine: Engine, cmd: list[str], request: EngineRequest, extra: Mapping[str, Any],
    timeout: float, usual: Callable[..., Any],
) -> Callable[..., Any]:
    """The early process's hand-over when it is the one this call would have started, else the usual executor."""
    same = warm.matches(
        warm_form_of(engine, cmd, request), extra["env"], request.review_knowledge, str(request.workdir), timeout,
    )
    if "on_stdout_line" not in extra and same:
        return functools.partial(warm.run, fallback=usual)
    log.info("미리 띄운 엔진이 이번 호출과 달라 버리고 새로 띄운다 : request=%s", request.request_id)
    warm.cancel()
    return usual


#: Env values stamped per start: the deadline the hooks read and the review
#: knowledge file this start wrote.
VOLATILE_ENV = frozenset({"TURN_DEADLINE", "TURN_DEADLINE_MONO", KNOWLEDGE_FILE_ENV})


def user_message_line(prompt: str) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}, ensure_ascii=False)


def _stable(env: Mapping[str, str]) -> dict[str, str]:
    return {name: value for name, value in env.items() if name not in VOLATILE_ENV}


@dataclass
class WarmTurn:
    process: StreamJsonRun
    argv: list[str]
    env: Mapping[str, str]
    knowledge: str
    knowledge_file: Path | None
    cwd: str = ""
    timeout: float = 0.0
    started: float = dataclasses.field(default_factory=time.monotonic)

    def matches(
        self, argv: list[str] | None, env: Mapping[str, str], knowledge: str, cwd: str, timeout: float,
    ) -> bool:
        return (
            argv == self.argv and _stable(env) == _stable(self.env) and knowledge == self.knowledge
            and cwd == self.cwd and timeout == self.timeout
        )

    def run(
        self, cmd: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None = None,
        on_stdout_line: Callable[[str], None] | None = None,
        *, fallback: Callable[..., Any],
    ) -> Any:
        """Same call shape as a Transport; the prompt is the last element of the command it would have run.

        `fallback` is the usual way of running `cmd`, used when the prompt cannot be handed over.
        """
        entered = time.monotonic()
        lead = entered - self.started
        log.info("미리 띄운 엔진에 프롬프트를 전달한다 : pid=%d 기동 후 %.2f초", self.process.pid, lead)
        try:
            try:
                self.process.send(user_message_line(cmd[-1]))
            except (OSError, ValueError):
                log.warning("미리 띄운 엔진에 프롬프트를 쓰지 못해 버리고 새로 띄운다 : pid=%d", self.process.pid)
                self.process.cancel()
                remaining = timeout - (time.monotonic() - entered)
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout) from None
                return fallback(cmd, cwd=cwd, timeout=remaining, env=env, on_stdout_line=on_stdout_line)
            return self.process.result()
        finally:
            self._drop_file()

    def cancel(self) -> None:
        self.process.cancel()
        self._drop_file()

    def _drop_file(self) -> None:
        if self.knowledge_file is not None:
            with contextlib.suppress(OSError):
                self.knowledge_file.unlink()


class WarmRegistry:
    """Started-but-unclaimed turns by request id."""

    def __init__(self) -> None:
        self._items: dict[str, WarmTurn] = {}
        self._lock = threading.Lock()

    def put(self, key: str, turn: WarmTurn) -> None:
        with self._lock:
            previous = self._items.get(key)
            self._items[key] = turn
        if previous is not None:
            previous.cancel()

    def take(self, key: str) -> WarmTurn | None:
        with self._lock:
            return self._items.pop(key, None)

    def cancel(self, key: str) -> None:
        turn = self.take(key)
        if turn is not None:
            turn.cancel()


WARM_TURNS = WarmRegistry()
