"""Turns whose message only calls, greets or briefly complains get a short plan without the planner."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

#: Set by the pipeline to CALL or FEEDBACK on a turn that needs no planner; absent otherwise.
SHORT_CALL_ENV = "SCA_PLAN_SHORT_CALL"
CALL = "1"
FEEDBACK = "feedback"
FEEDBACK_CONTEXT = (
    "[짧은 피드백] 이 메시지는 작업 지시가 아닌 짧은 피드백이다. "
    "planner, 작업자, 도구 호출 없이 한두 문장으로 바로 답한다. 원인 조사나 수정은 지시를 받은 뒤에 시작한다"
)
GREETINGS = ("안녕", "안녕하세요", "하이", "hi", "hello")
_MENTION = re.compile(r"<[@!][^>]*>")
# A closed list matched against the whole message: anything with a verb of action, a question word
# or an unlisted word keeps the planner, since a directive taken as feedback loses work.
_COMPLAINT = re.compile(
    r"(?:아|하|휴|에휴)?"
    r"(?:(?:응답|답변|답|속도)(?:이|가|은|는)?)?"
    r"(?:너무|넘|진짜|정말|되게|겁나|존나|완전|아직도|또|좀|개)*"
    r"(?:느려(?:요|터졌(?:어|네|다))?|느리(?:다|네|네요|구나|잖아|잖아요)|느림"
    r"|답답(?:해|해요|하다|하네|하네요)?|별로(?:야|다|네|네요|예요)?|구려|구리(?:다|네)|짜증(?:나|나네|난다)?)"
    r"[ㅠㅜㅋㅎ]*"
)


def _bare(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


def is_call_only(text: str, call_names: Any) -> bool:
    """The whole message, without mentions, spaces and punctuation, is a call name or a greeting."""
    body = _bare(_MENTION.sub("", text))
    return bool(body) and body in {_bare(word) for word in (*call_names, *GREETINGS)}


def is_feedback(text: str, call_names: Any) -> bool:
    """The whole message, with an optional leading call name, is a bare complaint."""
    body = _bare(_MENTION.sub("", text))
    for name in filter(None, map(_bare, call_names)):
        if body.startswith(name):
            body = body.removeprefix(name).removeprefix("야")
            break
    return _COMPLAINT.fullmatch(body) is not None


def kind(text: str, call_names: Any) -> str:
    if is_call_only(text, call_names):
        return CALL
    return FEEDBACK if is_feedback(text, call_names) else ""


def context(env: Mapping[str, str] | None = None) -> str:
    """The UserPromptSubmit line for a short turn; "" when the message alone already reads as one."""
    source = env if env is not None else os.environ
    return FEEDBACK_CONTEXT if source.get(SHORT_CALL_ENV) == FEEDBACK else ""


def short_call(env: Mapping[str, str] | None = None) -> bool:
    return (env if env is not None else os.environ).get(SHORT_CALL_ENV) in (CALL, FEEDBACK)


def begin(plan: Path, stale: Iterable[Path], write: Callable[[Path, dict[str, Any]], None]) -> bool:
    """Drop the previous turn's files; on a short call, record the plan and return True."""
    for path in (plan, *stale):
        path.unlink(missing_ok=True)
    plan.parent.mkdir(parents=True, exist_ok=True)
    if not short_call():
        return False
    now = time.time()
    write(plan, {"status": "ok", "type": "short", "branches": [], "started_at": now, "finished_at": now})
    return True
