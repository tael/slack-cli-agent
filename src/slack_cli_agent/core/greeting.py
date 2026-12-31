"""One tool-less model call on a short persona prompt: a greeting-only owner DM, or a chat message (chat_call)."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..engine.base import EngineResponse, Usage
from ..engine.claude import _USAGE_KEY_MAP, _actual_model
from ..engine.claude_result import result_event
from ..engine.environment import keep_tmp_dir
from ..prompt.sections import is_silent
from .markers import strip_control_tags
from .oneshot_claude import OneShotClaude, OneShotResult, claude_executable
from .standby_call import START_ERRORS, CallSpec, Standby, answer, start_waiting

log = logging.getLogger(__name__)

ENGINE = "claude"
MODEL = "haiku"
EFFORT = "low"
#: The usual path still has to run after this, so a stuck call is dropped early.
TIMEOUT_SEC = 6.0
MAX_PROMPT_BYTES = 3000
MAX_REPLY_CHARS = 300
#: A one-line greeting needs no thinking.
CALL_ENV = {"MAX_THINKING_TOKENS": "0"}
RULES = (
    "# 이번 턴\n\n"
    "- 소유자가 인사만 보냈다. 위의 이름과 말투로 짧은 인사 한 문장만 답한다. "
    "인사를 쓰지 말라는 규칙은 이번 턴에 적용하지 않는다\n"
    "- 도구, 파일, 지난 대화가 없는 호출이다. 시각, 작업 상태, 확인한 일을 지어내지 않고 작업을 약속하지 않는다\n"
    "- 제목, 목록, 멘션, 대괄호 표식을 쓰지 않는다"
)
#: The whole reply of a call that leaves the message to the usual path.
HANDOFF = "[[WORK]]"
HANDOFF_REASON = "handoff"
#: Key on a response's raw: "" when the waiting process answered, else the reason it did not.
PREWARM_RAW_KEY = "greeting_prewarm_miss"
_MENTION = re.compile(r"<[@!#]")


@dataclass(frozen=True)
class CallProfile:
    """What sets one kind of short call apart from another."""

    model: str
    effort: str
    rules: str
    timeout_sec: float
    max_prompt_bytes: int
    max_reply_chars: int


GREETING = CallProfile(
    model=MODEL, effort=EFFORT, rules=RULES, timeout_sec=TIMEOUT_SEC, max_prompt_bytes=MAX_PROMPT_BYTES,
    max_reply_chars=MAX_REPLY_CHARS,
)


def system_prompt(persona: str, profile: CallProfile = GREETING) -> str:
    """The head of the persona file, cut at a line end, then the rules of this turn."""
    left = profile.max_prompt_bytes - len(profile.rules.encode()) - 2
    kept: list[str] = []
    for line in persona.splitlines():
        left -= len(line.encode()) + 1
        if left < 0:
            break
        kept.append(line)
    return "\n".join(kept).rstrip() + "\n\n" + profile.rules


def _failed(reason: str, elapsed: float = 0.0) -> EngineResponse:
    return EngineResponse(
        ok=False, body="", session_id=None, model_actual=None, elapsed=elapsed, turns=None, usage=None,
        failure_reason=reason, engine=ENGINE,
    )


def read_result(result: OneShotResult, profile: CallProfile = GREETING) -> EngineResponse:
    """The reply, or a failure for anything that must not be posted."""
    if result.timed_out or result.error or result.returncode:
        reason = "timeout" if result.timed_out else result.error or "nonzero_exit"
        return _failed(reason, result.elapsed_sec)
    event = result_event(result.stdout)
    if event is None or event.get("is_error"):
        return _failed("bad_json" if event is None else "is_error", result.elapsed_sec)
    raw = str(event.get("result") or "").strip()
    if HANDOFF in raw:
        return _failed(HANDOFF_REASON, result.elapsed_sec)
    body = strip_control_tags(raw)[0].strip()
    if not body or is_silent(raw) or len(body) > profile.max_reply_chars or _MENTION.search(body):
        return _failed("unusable_reply", result.elapsed_sec)
    return EngineResponse(
        ok=True, body=body, session_id=None, model_actual=_actual_model(event), elapsed=result.elapsed_sec,
        turns=1, usage=Usage.from_native(event.get("usage"), _USAGE_KEY_MAP), model_asked=profile.model, engine=ENGINE,
    )


@dataclass
class GreetingCall:
    persona: Path
    workdir: Path
    environment: Callable[[], Mapping[str, str]]
    #: The engine serving the bot now; a switch to another engine leaves this path unused.
    serving: Callable[[], str]
    binary: Callable[[], Path | None] = lambda: None
    #: Whether open() keeps a process waiting for the next greeting.
    prewarm: bool = True
    profile: CallProfile = GREETING
    standby: Standby = field(init=False)

    def __post_init__(self) -> None:
        self.standby = Standby(self._standby_spec)

    def open(self) -> None:
        if self.prewarm:
            self.standby.open()

    def close(self) -> None:
        self.standby.close()

    def __call__(self, text: str) -> EngineResponse:
        """Never raises: any failure is a response with ok=False."""
        started = time.monotonic()
        miss: str | None = None
        timeout = self.profile.timeout_sec
        try:
            if self.serving() != ENGINE:
                return _failed("other_engine")
            spec = self._spec()
            run, miss = self.standby.take(spec)
            result = answer(run or start_waiting(spec, timeout), text, timeout)
            response = read_result(replace(result, elapsed_sec=time.monotonic() - started), self.profile)
        except START_ERRORS as exc:
            log.warning("도구 없는 단발 호출 실패", exc_info=True)
            response = _failed(type(exc).__name__, time.monotonic() - started)
        self.standby.refresh()
        return response if miss is None else replace(response, raw={PREWARM_RAW_KEY: miss})

    def _spec(self) -> CallSpec:
        persona = self.persona.read_text(encoding="utf-8")
        keep_tmp_dir(self.workdir)
        env = {**self.environment(), **CALL_ENV}
        call = OneShotClaude(
            "", model=self.profile.model, env=env, timeout_sec=self.profile.timeout_sec,
            executable=claude_executable(self.binary(), env),
        )
        call.use_system_prompt(system_prompt(persona, self.profile))
        call.use_effort(self.profile.effort)
        return CallSpec(command=tuple(call.command), cwd=self.workdir, env=call.env)

    def _standby_spec(self) -> CallSpec | None:
        return self._spec() if self.serving() == ENGINE else None


def prewarm_audit_fields(response: EngineResponse) -> dict[str, Any]:
    """Whether the call used the waiting process, and why not; empty when no process was asked for."""
    miss = response.raw.get(PREWARM_RAW_KEY)
    if miss is None:
        return {}
    return {"fast_path_prewarm": False, "fast_path_prewarm_miss": miss} if miss else {"fast_path_prewarm": True}
