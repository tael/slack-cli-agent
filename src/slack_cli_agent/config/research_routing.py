"""Optional Gemini-first routing for the lookup worker.

With a gemini engine whose binary resolves on this host the note names that
binary, model and effort, all taken from the engine spec, the engine options
or the environment. Without one the note names the agy-run wrapper instead,
when the agy binary resolves, so the route does not depend on the engine type.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .gemini_worker import AGY_BINARY, AGY_BINARY_ENV, BRIEF_EFFORT, BRIEF_TIMEOUT_SEC

if TYPE_CHECKING:
    from .profile import EngineSpec, Profile

DISABLE_ENV = "SCA_RESEARCH_GEMINI"
MODEL_ENV = "SCA_RESEARCH_GEMINI_MODEL"
MODEL_OPTION = "research_gemini_model"
EFFORT_OPTION = "research_gemini_effort"
DEFAULT_EFFORT = BRIEF_EFFORT

_OFF = frozenset({"0", "false", "no", "off"})

_CASES = """- 먼저 Gemini 로 한 번 조회하는 경우 : 공개 웹 조사, 유튜브·영상 요약, 아주 긴 PDF·서증 문서 요약, 교차검증
- 비밀값, 개인정보, 내부 파일 내용은 질문에 넣지 않는다. 그런 요청은 Gemini 를 거치지 않는다
- 실패, 타임아웃, 빈 결과, 쿼터 오류면 WebSearch, WebFetch 로 진행한다. 같은 조회를 다시 보내지 않는다
- 답에 쓰는 URL 은 WebFetch 로 한 번 확인한다. 확인하지 못한 URL 은 미확인이라고 적는다
"""

ENGINE_CLAUSE_TEMPLATE = """

## 공개 웹 조사는 Gemini 먼저

- 아래 형태의 조회를 Bash 로 한다
  `cd /tmp && {binary} --output-format json --model {model} --effort {effort} --print-timeout {timeout}s -p "<질문>"`
""" + _CASES + """- 위 명령은 Bash 를 curl 로 제한한 앞 절의 예외다. 이 바이너리 외 다른 명령은 그대로 쓰지 않는다
"""

WRAPPER_CLAUSE_TEMPLATE = """

## 공개 웹 조사는 Gemini 먼저

- 아래 형태의 조회를 Bash 로 한다
  `{wrapper} '<질문>'`
""" + _CASES + """- 위 래퍼는 Bash 를 curl 로 제한한 앞 절의 예외다
- 래퍼 출력에 `GEMINI_FALLBACK` 줄이 있으면 WebSearch, WebFetch 로 진행한다
"""

WRAPPER_COMMAND = "slack-cli-agent agy-run --brief"


@dataclass(frozen=True)
class ResearchGemini:
    binary: str
    model: str
    effort: str

    def clause(self) -> str:
        return ENGINE_CLAUSE_TEMPLATE.format(
            binary=self.binary, model=self.model, effort=self.effort, timeout=BRIEF_TIMEOUT_SEC,
        )


@dataclass(frozen=True)
class ResearchWrapper:
    def clause(self) -> str:
        return WRAPPER_CLAUSE_TEMPLATE.format(wrapper=WRAPPER_COMMAND)


def research_route(
    profile: Profile, research_engine_types: frozenset[str], env: Mapping[str, str] | None = None,
) -> ResearchGemini | ResearchWrapper | None:
    """The research note for lookup: the engine route, else the agy-run wrapper, else None."""
    source = os.environ if env is None else env
    if str(source.get(DISABLE_ENV, "")).strip().lower() in _OFF:
        return None
    engine = gemini_research(profile, research_engine_types, env)
    if engine is not None:
        return engine
    return ResearchWrapper() if _agy_resolves(source) else None


def _agy_resolves(source: Mapping[str, str]) -> bool:
    return bool(shutil.which(_text(source.get(AGY_BINARY_ENV)) or AGY_BINARY))


def gemini_research(
    profile: Profile, research_engine_types: frozenset[str], env: Mapping[str, str] | None = None,
) -> ResearchGemini | None:
    """The engine route for lookup, or None when no engine of `research_engine_types` is usable here."""
    source = os.environ if env is None else env
    if str(source.get(DISABLE_ENV, "")).strip().lower() in _OFF:
        return None
    spec = _research_spec(profile, research_engine_types)
    if spec is None:
        return None
    resolved = shutil.which(str(spec.binary))
    if not resolved:
        return None
    model = (
        _text(spec.options.get(MODEL_OPTION))
        or _text(source.get(MODEL_ENV))
        or _text(spec.model)
    )
    if not model:
        return None
    effort = _text(spec.options.get(EFFORT_OPTION)) or DEFAULT_EFFORT
    return ResearchGemini(binary=str(spec.binary), model=model, effort=effort)


def _research_spec(profile: Profile, research_engine_types: frozenset[str]) -> EngineSpec | None:
    for spec in (profile.primary_engine, profile.fallback_engine):
        if spec is not None and spec.type in research_engine_types:
            return spec
    return None


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
