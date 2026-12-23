"""The model call of a greeting-only owner DM: one tool-less run on a short persona prompt."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from subprocess import SubprocessError

from ..engine.base import EngineResponse, Usage
from ..engine.claude import _USAGE_KEY_MAP, _actual_model
from ..engine.claude_result import result_event
from ..prompt.sections import is_silent
from .errors import ConfigError
from .markers import strip_control_tags
from .oneshot_claude import OneShotClaude, OneShotResult, claude_executable

log = logging.getLogger(__name__)

ENGINE = "claude"
MODEL = "haiku"
EFFORT = "low"
#: The usual path still has to run after this, so a stuck call is dropped early.
TIMEOUT_SEC = 6.0
MAX_PROMPT_BYTES = 3000
MAX_REPLY_CHARS = 300
#: A one-line greeting needs no thinking, and thinking adds about half a second.
CALL_ENV = {"MAX_THINKING_TOKENS": "0"}
RULES = (
    "# 이번 턴\n\n"
    "- 소유자가 인사만 보냈다. 위의 이름과 말투로 짧은 인사 한 문장만 답한다. "
    "인사를 쓰지 말라는 규칙은 이번 턴에 적용하지 않는다\n"
    "- 도구, 파일, 지난 대화가 없는 호출이다. 시각, 작업 상태, 확인한 일을 지어내지 않고 작업을 약속하지 않는다\n"
    "- 제목, 목록, 멘션, 대괄호 표식을 쓰지 않는다"
)
_MENTION = re.compile(r"<[@!#]")


def system_prompt(persona: str) -> str:
    """The head of the persona file, cut at a line end, then the rules of this turn."""
    left = MAX_PROMPT_BYTES - len(RULES.encode()) - 2
    kept: list[str] = []
    for line in persona.splitlines():
        left -= len(line.encode()) + 1
        if left < 0:
            break
        kept.append(line)
    return "\n".join(kept).rstrip() + "\n\n" + RULES


def _failed(reason: str, elapsed: float = 0.0) -> EngineResponse:
    return EngineResponse(
        ok=False, body="", session_id=None, model_actual=None, elapsed=elapsed, turns=None, usage=None,
        failure_reason=reason, engine=ENGINE,
    )


def read_result(result: OneShotResult) -> EngineResponse:
    """The reply, or a failure for anything that must not be posted as a greeting."""
    if result.timed_out or result.error or result.returncode:
        reason = "timeout" if result.timed_out else result.error or "nonzero_exit"
        return _failed(reason, result.elapsed_sec)
    event = result_event(result.stdout)
    if event is None or event.get("is_error"):
        return _failed("bad_json" if event is None else "is_error", result.elapsed_sec)
    raw = str(event.get("result") or "").strip()
    body = strip_control_tags(raw)[0].strip()
    if not body or is_silent(raw) or len(body) > MAX_REPLY_CHARS or _MENTION.search(body):
        return _failed("unusable_reply", result.elapsed_sec)
    return EngineResponse(
        ok=True, body=body, session_id=None, model_actual=_actual_model(event), elapsed=result.elapsed_sec,
        turns=1, usage=Usage.from_native(event.get("usage"), _USAGE_KEY_MAP), model_asked=MODEL, engine=ENGINE,
    )


@dataclass(frozen=True)
class GreetingCall:
    persona: Path
    workdir: Path
    environment: Callable[[], Mapping[str, str]]
    #: The engine serving the bot now; a switch to another engine leaves this path unused.
    serving: Callable[[], str]
    binary: Callable[[], Path | None] = lambda: None

    def __call__(self, text: str) -> EngineResponse:
        """Never raises: any failure is a response with ok=False."""
        try:
            if self.serving() != ENGINE:
                return _failed("other_engine")
            persona = self.persona.read_text(encoding="utf-8")
            self.workdir.mkdir(parents=True, exist_ok=True)
            env = {**self.environment(), **CALL_ENV}
            call = OneShotClaude(
                text, model=MODEL, env=env, timeout_sec=TIMEOUT_SEC, cwd=self.workdir,
                executable=claude_executable(self.binary(), env),
            )
            call.use_system_prompt(system_prompt(persona))
            call.use_effort(EFFORT)
            return read_result(call.run())
        except (OSError, ValueError, LookupError, RuntimeError, SubprocessError, ConfigError) as exc:
            log.warning("인사 단발 호출 실패", exc_info=True)
            return _failed(type(exc).__name__)
