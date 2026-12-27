"""Picks effort and model for one turn from the request text.

Profile settings.turn_routing shape; a missing block or `enabled` false changes nothing:

    {
      "enabled": true,
      "simple_effort": "low",
      "simple_max_chars": 40,
      "hard_model": "gemini-4-neon",
      "hard_min_chars": 400
    }

- simple: a short greeting, thanks, arithmetic or "what is X" with nothing to look up
  or carry out. It runs on `simple_effort`, the owner's turns included, when it opens a
  session. The agy cache is kept per effort, so a resumed conversation would be read
  uncached in full, which costs more than the lower effort saves.
- hard: at least two of long text, code, a reasoning request and numbered steps, or
  "ultrathink". It runs on `hard_model`; the default model answers when that fails.
  Kept narrow because a model change inside a conversation misses the prompt cache.
- Everything else keeps the channel's model and effort.

A bare yes or "go ahead" is not simple: it can approve real work.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

SIMPLE = "simple"
HARD = "hard"
DEFAULT = ""

DEFAULT_SIMPLE_EFFORT = "low"
DEFAULT_SIMPLE_MAX_CHARS = 40
DEFAULT_HARD_MIN_CHARS = 400
HARD_MIN_SIGNALS = 2
HARD_MIN_STEPS = 3

_MENTION = re.compile(r"<@[^>]+>")
_CHAT = re.compile(
    r"고마|감사|땡큐|안녕|수고|심심|웃겨|노잼|잘\s?자|[ㅋㅎ]{2,}"
    r"|한 단어(?:로|만)"
    r"|(?:뭐야|뭐지|뭔가요|무엇인가|무슨 뜻|뜻이야|의미야)[?？.\s]*$"
    r"|^\s*(?:hi|hello|hey|thanks|thank you)\b",
    re.IGNORECASE,
)
_ARITHMETIC = re.compile(r"^[\d\s+\-*/().]*\d\s*[+\-*/]\s*\d[\d\s+\-*/().]*(?:은|는|=)?[?？\s]*$")
#: Words that call for a lookup, an action or a cause, whatever else the text says.
_NEEDS_WORK = re.compile(
    r"https?:|```|[/\\]\w"
    r"|지금|현재|오늘|어제|내일|최근|이번|아까|일정|날씨|상태|사용량|버전|모델|채널|설정|로그|에러|오류|장애|파일|서버|메일"
    r"|왜|원인|확인|찾|조회|검색|조사|검토|정리|요약|분석|비교|계획|진행|실행|적용|변경|수정|삭제|배포|재기동"
    r"|해\s?줘|해봐|만들|고쳐|바꿔|보내|올려|꺼줘|켜줘|알려|읽어|써줘",
)
_REASONING = re.compile(
    r"원인\s?(?:분석|규명)|근본|부검|아키텍처|설계|리팩터|최적화|디버그|증명|트레이드오프|비교안|재발\s?방지"
    r"|5\s?why|\bRCA\b|root cause|architecture|trade-?off|step by step|refactor|prove\b",
    re.IGNORECASE,
)
_CODE = re.compile(r"```|Traceback \(most recent call last\)")
_STEP = re.compile(r"^\s*(?:\d+[.)]|[①-⑨])\s*\S", re.MULTILINE)


@dataclass(frozen=True)
class TurnRoute:
    model: str
    effort: str
    #: The model to rerun on when `model` fails; empty when the turn was not raised.
    fallback_model: str = ""
    kind: str = DEFAULT


def _positive(value: Any, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default


def classify(text: str, *, has_files: bool = False, config: Mapping[str, Any] | None = None) -> str:
    config = config or {}
    body = _MENTION.sub("", text or "").strip()
    if not body:
        return DEFAULT
    if "ultrathink" in body.lower():
        return HARD
    signals = (
        len(body) >= _positive(config.get("hard_min_chars"), DEFAULT_HARD_MIN_CHARS),
        _CODE.search(body) is not None,
        _REASONING.search(body) is not None,
        len(_STEP.findall(body)) >= HARD_MIN_STEPS,
    )
    if sum(signals) >= HARD_MIN_SIGNALS:
        return HARD
    if has_files or len(body) > _positive(config.get("simple_max_chars"), DEFAULT_SIMPLE_MAX_CHARS):
        return DEFAULT
    if _ARITHMETIC.match(body):
        return SIMPLE
    if _CHAT.search(body) and not _NEEDS_WORK.search(body):
        return SIMPLE
    return DEFAULT


def route_turn(
    config: Mapping[str, Any] | None, text: str, base: TurnRoute, *,
    low_allowed: bool = True, model_pinned: bool = False,
) -> TurnRoute:
    """`base` with the turn's effort or model changed.

    `low_allowed`: the turn opens a session and carries no file.
    `model_pinned`: the channel names its own model, which routing never replaces.
    """
    if not isinstance(config, Mapping) or config.get("enabled") is not True:
        return base
    kind = classify(text, config=config)
    if kind == SIMPLE and low_allowed:
        return TurnRoute(base.model, str(config.get("simple_effort") or DEFAULT_SIMPLE_EFFORT), kind=kind)
    hard_model = str(config.get("hard_model") or "")
    if kind == HARD and hard_model and hard_model != base.model and not model_pinned:
        return TurnRoute(hard_model, base.effort, fallback_model=base.model, kind=kind)
    return base
