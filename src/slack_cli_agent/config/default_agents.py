"""Core default subagents, shipped as package data.

A profile with no `agents` block still gets these on an engine that takes
them (Engine.takes_subagents). Profile.agents_for merges them under
the profile's own entries.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from ..core.errors import ConfigError
from . import gemini_worker
from .agent_definition import ADVISOR_NAME, HANDOFF_NAME, AgentDefinition

_PROMPT_DIR = Path(__file__).resolve().parent.parent / "assets" / "agents"

_READ = ("Read", "Grep", "Glob")

#: name -> (model, tools, description)
_TABLE: dict[str, tuple[str, tuple[str, ...], str]] = {
    "lookup": (
        "sonnet", (*_READ, "WebSearch", "WebFetch", "Bash"),
        (
            "조회 전용. 파일·웹 조회 갈래를 맡는다. Bash 는 curl 폴백에만 쓴다. Bash 집계는 analyst, 봇 "
            "기록은 probe, 슬랙은 slack 몫"
        ),
    ),
    "analyst": (
        "sonnet", (*_READ, "Bash", "WebSearch", "WebFetch"),
        (
            "분석. 조회에 git, gh, 집계 스크립트를 더한 갈래를 맡는다. 봇 기록은 probe, 결론 재대조는 verifier "
            "몫. 쓰기 없음"
        ),
    ),
    "executor": (
        "sonnet", (*_READ, "Bash", "Write", "Edit"),
        (
            "단계 실행 작업자. 계획된 작은 단계를 장부에 기록하며 순서대로 실행하고 승인 기록·취소도 부른다. "
            "브라우저와 키체인 스킬을 쓴다. 승인 필요 단계 앞에서 멈춘다"
        ),
    ),
    HANDOFF_NAME: (
        "sonnet", (*_READ, "Bash", "Write", "Edit", "WebSearch", "WebFetch"),
        (
            "넘겨받기. 다른 작업자에 맞지 않는 명령, 웹 조회, MCP 도구 호출을 메인 대신 실행하고 결과를 "
            "돌려준다. 장부 단계는 executor 몫"
        ),
    ),
    "coder": (
        "sonnet", (*_READ, "Edit", "Write", "Bash"),
        (
            "코드. 저장소 파일 수정과 시험·린트·주석 규약 검사를 맡는다. 노트는 vault, 문서 초안은 writer 몫. "
            "커밋·푸시 없음"
        ),
    ),
    "vault": (
        "sonnet", (*_READ, "Edit", "Write", "Bash"),
        "지식 노트. 옵시디언 볼트 노트 작성·갱신과 색인·링크를 맡는다. 코드는 coder, 문서 초안은 writer 몫",
    ),
    "probe": (
        "sonnet", (*_READ, "Bash"),
        (
            "운영 기록. 봇 로그·세션 기록·랭퓨즈 트레이스·state 조회와 집계를 맡는다. 외부 원천은 analyst, "
            "슬랙은 slack 몫. 쓰기 없음"
        ),
    ),
    "verifier": (
        "opus", (*_READ, "Bash"),
        (
            "검증. 메인이 낸 결론 하나를 정해 준 원천에 다시 대조해 판정한다. 새 조사는 analyst·probe, 슬랙은 "
            "slack 몫. 쓰기 없음"
        ),
    ),
    "writer": (
        "sonnet", (*_READ, "Write", "Edit"),
        "초안. 보고서·제안서·1pager 같은 긴 문서를 지정 경로에 쓴다. 볼트 노트는 vault, 코드는 coder 몫. 발송 없음",
    ),
    "slack": (
        "sonnet", (*_READ, "Bash"),
        (
            "슬랙 조회. 이 봇이 닿는 슬랙의 채널·스레드·검색을 slack-read 스킬로 읽는다. 슬랙 밖 조회는 "
            "lookup·analyst·probe 몫. 전송·수정 없음"
        ),
    ),
    gemini_worker.WORKER_NAME: (
        "sonnet", ("Bash",),
        (
            "Gemini 위임. 공개 유튜브 요약, 일반 학습 노트 본문 초안, 넓은 웹 리서치 수집을 agy 래퍼로 맡긴다. "
            "개인 자료·볼트 쓰기·봇 설정은 받지 않는다. 한도·타임아웃이면 폴백 표식만 돌려준다"
        ),
    ),
    ADVISOR_NAME: (
        "", (*_READ, "Bash"),
        (
            "조언. 결정·설계·원인 판정 하나를 근거에 대조해 권고와 반대 근거, 남은 위험을 짧게 돌려준다. "
            "쓰기·발송·작업자 호출 없음"
        ),
    ),
}


def default_agents() -> dict[str, AgentDefinition]:
    """name -> AgentDefinition with the prompt read from the package assets.

    The advisor's model is left empty here; Profile.agents_for fills it from
    the engine's advisor setting. The gemini worker is left out unless its
    flag is on. Callers must not mutate the result.
    """
    table = _all_agents()
    if gemini_worker.enabled():
        return table
    return {name: agent for name, agent in table.items() if name != gemini_worker.WORKER_NAME}


@lru_cache(maxsize=1)
def _all_agents() -> dict[str, AgentDefinition]:
    table: dict[str, AgentDefinition] = {}
    for name, (model, tools, description) in _TABLE.items():
        path = _PROMPT_DIR / f"{name}.md"
        try:
            prompt = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ConfigError(f"기본 작업자 {name} 의 프롬프트를 읽지 못했다 : {path}") from exc
        table[name] = AgentDefinition(
            name=name, description=description, prompt=prompt, model=model,
            tools=tools, prompt_file=path,
        )
    return table
