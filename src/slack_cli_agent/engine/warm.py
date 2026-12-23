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
import logging
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ..core.audit_warm import WARM_RAW_KEY
from ..guard.finish_review import KNOWLEDGE_FILE_ENV
from .signal_ledger import SOURCE_SILENCE_WATCHDOG
from .stream_json import EngineSilent

if TYPE_CHECKING:
    from .base import Engine, EngineRequest, EngineResponse
    from .stream import StreamedProcess

log = logging.getLogger(__name__)


class WarmProcess(Protocol):
    """An engine process that waits for its prompt (StreamJsonRun, or SdkRun over it)."""

    @property
    def pid(self) -> int: ...

    def send_prompt(self, prompt: str) -> None:
        """OSError or ValueError when the prompt cannot be delivered."""

    def result(
        self, silence_limit: float | None = None, on_silent: Callable[[float], None] | None = None,
    ) -> StreamedProcess: ...

    def cancel(self, source: str = ...) -> None: ...


@runtime_checkable
class WarmGate(Protocol):
    """What the pipeline asks before spending work on an early start (ClaudeEngine, and FallbackEngine over it)."""

    def can_warm(self, request: EngineRequest) -> bool: ...


@runtime_checkable
class WarmCapable(WarmGate, Protocol):
    """An engine that can be started ahead of its prompt (ClaudeEngine with the stream_json and prewarm options)."""

    def warm_form(self, cmd: list[str], request: EngineRequest) -> list[str] | None: ...

    def start_warm(
        self, request: EngineRequest, argv: list[str], timeout: float, env: Mapping[str, str],
    ) -> WarmProcess: ...


#: Why a request's engine start did not take over an early process. These are the values of the audit
#: row's `warm_miss_reason`; the aggregation groups on them, so a rename needs the readers changed too.
MISS_UNSUPPORTED_ENGINE = "unsupported_engine"
MISS_INTERACTIVE = "interactive"
MISS_STREAM_JSON_OFF = "stream_json_off"
MISS_PREWARM_OFF = "prewarm_off"
MISS_ENGINE_SWITCHED = "engine_switched"
MISS_ACCOUNT_ROTATION = "account_rotation"
MISS_NO_WARM_FORM = "no_warm_form"
MISS_START_FAILED = "start_failed"
MISS_NONE_PREPARED = "none_prepared"
MISS_CONSUMED = "consumed"
MISS_PROGRESS_SINK = "progress_sink"
MISS_WRITE_FAILED = "write_failed"
MISS_SILENT_ENGINE = "silent_engine"
MISS_RETRY_ATTEMPT = "retry_attempt"
MISS_MISMATCH_PREFIX = "mismatch_"


def engine_can_warm(engine: Engine, request: EngineRequest) -> bool:
    return isinstance(engine, WarmGate) and engine.can_warm(request)


def warm_block_reason(engine: Engine, request: EngineRequest) -> str:
    """Why `engine_can_warm` is false, as a MISS_* value; the engine names it when it can."""
    reason = getattr(engine, "warm_block_reason", None)
    named = reason(request) if callable(reason) else ""
    return named if isinstance(named, str) and named else MISS_UNSUPPORTED_ENGINE


def warm_form_of(engine: Engine, cmd: list[str], request: EngineRequest) -> list[str] | None:
    return engine.warm_form(cmd, request) if isinstance(engine, WarmCapable) else None

def warm_executor(
    warm: WarmTurn, engine: Engine, cmd: list[str], request: EngineRequest, extra: Mapping[str, Any],
    timeout: float, usual: Callable[..., Any],
) -> tuple[Callable[..., Any], str]:
    """The early process's hand-over when it is the one this call would have started, else the usual executor.

    The second value is the MISS_* reason the usual executor was chosen, "" for the hand-over.
    """
    reason = warm.mismatch(
        warm_form_of(engine, cmd, request), extra["env"], request.review_knowledge, str(request.workdir), timeout,
    )
    if not reason and "on_stdout_line" in extra:
        reason = MISS_PROGRESS_SINK
    if not reason:
        return functools.partial(warm.run, fallback=usual), ""
    log.info("미리 띄운 엔진이 이번 호출과 달라 버리고 새로 띄운다 : request=%s 사유=%s", request.request_id, reason)
    warm.cancel()
    return usual, reason


#: Seconds without any output after the prompt at which an early process is reported as silent; it is
#: ended only when the turn has a kill limit set.
WARM_SILENCE_REPORT_SEC = 60.0

#: Env values stamped per start: the deadline the hooks read and the review
#: knowledge file this start wrote.
VOLATILE_ENV = frozenset({"TURN_DEADLINE", "TURN_DEADLINE_MONO", KNOWLEDGE_FILE_ENV})


def _stable(env: Mapping[str, str]) -> dict[str, str]:
    return {name: value for name, value in env.items() if name not in VOLATILE_ENV}


@dataclass
class WarmTurn:
    process: WarmProcess
    argv: list[str]
    env: Mapping[str, str]
    knowledge: str
    knowledge_file: Path | None
    cwd: str = ""
    timeout: float = 0.0
    started: float = dataclasses.field(default_factory=time.monotonic)

    #: Seconds of silence after which the process is ended and the call runs the usual way; 0 never ends it.
    silence_kill_sec: float = 0.0

    #: Set when the usual executor ran instead of this process, with the MISS_* reason.
    fell_back: bool = False
    fallback_reason: str = ""

    def mismatch(
        self, argv: list[str] | None, env: Mapping[str, str], knowledge: str, cwd: str, timeout: float,
    ) -> str:
        """The first thing that differs from what this call would have started, or "" when nothing does."""
        checks = (
            ("argv", argv == self.argv), ("env", _stable(env) == _stable(self.env)),
            ("knowledge", knowledge == self.knowledge), ("cwd", cwd == self.cwd),
            ("timeout", timeout == self.timeout),
        )
        return next((f"{MISS_MISMATCH_PREFIX}{name}" for name, same in checks if not same), "")

    def matches(
        self, argv: list[str] | None, env: Mapping[str, str], knowledge: str, cwd: str, timeout: float,
    ) -> bool:
        return not self.mismatch(argv, env, knowledge, cwd, timeout)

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

        def run_usual(reason: str) -> Any:
            self.fell_back = True
            self.fallback_reason = reason
            remaining = timeout - (time.monotonic() - entered)
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            return fallback(cmd, cwd=cwd, timeout=remaining, env=env, on_stdout_line=on_stdout_line)

        try:
            try:
                self.process.send_prompt(cmd[-1])
            except (OSError, ValueError):
                log.warning("미리 띄운 엔진에 프롬프트를 쓰지 못해 버리고 새로 띄운다 : pid=%d", self.process.pid)
                self.process.cancel()
                return run_usual(MISS_WRITE_FAILED)
            try:
                if self.silence_kill_sec > 0:
                    return self.process.result(silence_limit=self.silence_kill_sec)
                return self.process.result(WARM_SILENCE_REPORT_SEC, self._report_silence)
            except EngineSilent as silent:
                log.warning(
                    "미리 띄운 엔진이 프롬프트를 받고 %.0f초 동안 출력이 없어 종료하고 새로 띄운다"
                    " : pid=%d 종료 주체=무응답 감시",
                    silent.limit, silent.pid,
                )
                self.process.cancel(SOURCE_SILENCE_WATCHDOG)
                return run_usual(MISS_SILENT_ENGINE)
        finally:
            self._drop_file()

    def _report_silence(self, limit: float) -> None:
        log.warning(
            "미리 띄운 엔진이 프롬프트를 받고 %.0f초 동안 출력이 없다. 종료하지 않고 기다린다 : pid=%d",
            limit, self.process.pid,
        )

    def cancel(self) -> None:
        self.process.cancel()
        self._drop_file()

    def _drop_file(self) -> None:
        if self.knowledge_file is not None:
            with contextlib.suppress(OSError):
                self.knowledge_file.unlink()


#: Bound on the request ids kept for miss reasons, so a request that never reaches the runner leaks nothing.
MISS_NOTES_LIMIT = 512


class WarmRegistry:
    """Started-but-unclaimed turns by request id, and why a request has none."""

    def __init__(self) -> None:
        self._items: dict[str, WarmTurn] = {}
        self._misses: dict[str, str] = {}
        self._taken: deque[str] = deque(maxlen=MISS_NOTES_LIMIT)
        self._lock = threading.Lock()

    def note_miss(self, key: str, reason: str) -> None:
        """Remembers why no early process exists for the request; the first reason noted wins."""
        if not key:
            return
        with self._lock:
            if key not in self._misses and len(self._misses) >= MISS_NOTES_LIMIT:
                self._misses.pop(next(iter(self._misses)))
            self._misses.setdefault(key, reason)

    def miss_reason(self, key: str) -> str:
        """The reason noted for the request (consumed once), else why an absent entry is absent."""
        with self._lock:
            noted = self._misses.pop(key, "")
            return noted or (MISS_CONSUMED if key in self._taken else MISS_NONE_PREPARED)

    def put(self, key: str, turn: WarmTurn) -> None:
        with self._lock:
            previous = self._items.get(key)
            self._items[key] = turn
        if previous is not None:
            previous.cancel()

    def take(self, key: str) -> WarmTurn | None:
        with self._lock:
            turn = self._items.pop(key, None)
            if turn is not None:
                self._taken.append(key)
            return turn

    def cancel(self, key: str) -> None:
        turn = self.take(key)
        with self._lock:
            self._misses.pop(key, None)
        if turn is not None:
            turn.cancel()


WARM_TURNS = WarmRegistry()


def claim_warm(index: int, request_id: str) -> tuple[WarmTurn | None, str]:
    """The early process for the first attempt of the request, else the reason there is none."""
    if index > 0:
        return None, MISS_RETRY_ATTEMPT
    if not request_id:
        return None, MISS_NONE_PREPARED
    warm = WARM_TURNS.take(request_id)
    return (warm, "") if warm is not None else (None, WARM_TURNS.miss_reason(request_id))


def with_warm_outcome(response: EngineResponse, warm: WarmTurn | None, miss: str) -> EngineResponse:
    """Stamps whether this call ran on the early process and, when not, why (read by the audit row)."""
    if warm is not None and warm.fell_back:
        miss = warm.fallback_reason or MISS_WRITE_FAILED
    hit = warm is not None and not miss
    return dataclasses.replace(
        response, raw={**response.raw, WARM_RAW_KEY: {"hit": hit, "miss": "" if hit else miss}},
    )
