"""Turns whose message only calls, greets or briefly reacts get a short plan without the planner."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from . import main_direct

#: Set by the pipeline to CALL or FEEDBACK on a turn that needs no planner; absent otherwise.
SHORT_CALL_ENV = "SCA_PLAN_SHORT_CALL"
CALL = "1"
FEEDBACK = "feedback"
FEEDBACK_CONTEXT = (
    "[짧은 피드백] 이 메시지는 작업 지시가 아닌 짧은 피드백·감탄·인사다. "
    "planner, 작업자, 도구 호출 없이 한두 문장으로 바로 답한다. 원인 조사나 수정은 지시를 받은 뒤에 시작한다"
)
GREETINGS = ("안녕", "안녕하세요", "하이", "hi", "hello")
_MENTION = re.compile(r"<[@!][^>]*>")
# Closed lists matched against the whole message: anything with a verb of action, a question word
# or an unlisted word keeps the planner, since a directive taken as feedback loses work.
# Words that can approve a pending proposal (yes, ok, good, go) stay unlisted for the same reason.
_INTENSIFIER = r"(?:너무|넘|진짜|정말|되게|겁나|존나|완전|아직도|또|좀|개)"
_SUBJECT = r"(?:(?:응답|답변|답|속도)(?:이|가|은|는)?)?"
_COMPLAINT = (
    r"느려(?:요|터졌(?:어|네|다))?|느리(?:다|네|네요|구나|잖아|잖아요)|느림"
    r"|답답(?:해|해요|하다|하네|하네요)?|별로(?:야|다|네|네요|예요)?|구려|구리(?:다|네)|짜증(?:나|나네|난다)?"
    r"|심하(?:다|네)|심해|너무(?:하다|하네|해)|실망(?:이야|이다|스럽네)?|최악(?:이야|이다|이네)?"
    r"|엉망(?:이야|이다|이네)|황당(?:하다|하네|해)?|어이없(?:어|다|네)|멍청(?:하네|하다|해|이)|바보(?:야)?"
)
_REACTION = (
    r"대박(?:이다|이네)?|미쳤(?:다|네|어)|최고(?:야|다|네|예요)?|신기(?:하다|하네|해)|웃기(?:다|네)|웃겨"
    r"|고마워(?:요)?|고맙(?:다|네|습니다)|감사(?:해|해요|합니다)?|땡큐|ㄱㅅ|수고(?:했어|했어요|해|하셨습니다)?"
    r"|고생(?:했어|했어요|많았어|많았어요)|잘했(?:어|다|네|어요)|그렇구나|그렇군(?:요)?|그렇네(?:요)?"
    r"|반가(?:워|워요)|좋은아침(?:이야|입니다)?|잘자(?:요)?|안녕(?:하세요)?|하이|hello|hi"
)
_EXCLAMATION = r"아하|아오|아놔|에휴|우와|헐|헉|흠|음|아|와|하|휴|ㅋ|ㅎ|ㅠ|ㅜ"
_FEEDBACK = re.compile(
    rf"(?:{_EXCLAMATION}|{_REACTION}|{_SUBJECT}{_INTENSIFIER}*(?:{_COMPLAINT}))+"
)
#: Longer messages are not "short"; the cap also bounds backtracking.
_FEEDBACK_MAX_CHARS = 20


def _bare(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


def is_call_only(text: str, call_names: Any) -> bool:
    """The whole message, without mentions, spaces and punctuation, is a call name or a greeting."""
    body = _bare(_MENTION.sub("", text))
    return bool(body) and body in {_bare(word) for word in (*call_names, *GREETINGS)}


def is_feedback(text: str, call_names: Any) -> bool:
    """The whole message, with an optional call name at either end, only complains or reacts."""
    body = _bare(_MENTION.sub("", text))
    for name in filter(None, map(_bare, call_names)):
        if body.startswith(name):
            body = body.removeprefix(name).removeprefix("야").removeprefix("아")
        elif body.endswith((name, name + "야", name + "아")):
            body = body[: body.rindex(name)]
    return len(body) <= _FEEDBACK_MAX_CHARS and _FEEDBACK.fullmatch(body) is not None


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


def feedback_turn(env: Mapping[str, str] | None = None) -> bool:
    """A reaction, not a call or greeting: the answer owes no lookup or follow-up work."""
    return (env if env is not None else os.environ).get(SHORT_CALL_ENV) == FEEDBACK


def off(data: Mapping[str, Any], paths: Iterable[Callable[[str], Path]]) -> str:
    """The start result of a turn without the plan flow. A single-loop one also drops the earlier turn's plan:
    agent_cap would time this request from that plan's start."""
    transcript = data.get("transcript_path")
    if transcript and not data.get("agent_id") and main_direct.enabled():
        for path in paths:
            path(str(transcript)).unlink(missing_ok=True)
    return "off"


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
