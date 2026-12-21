"""Planner-side worker names and role lines (stdlib only, used by plan_start)."""

from __future__ import annotations

from slack_cli_agent.config.gemini_worker import WORKER_NAME as GEMINI

#: One planner line per worker; delegate_line keeps the registered ones.
WORKER_ROLES = {
    "lookup": "lookup 파일·웹 조회",
    "analyst": "analyst git·gh·집계 실행",
    "probe": "probe 봇 로그·세션·트레이스·state",
    "slack": "slack 슬랙 읽기",
    "coder": "coder 저장소 코드 수정",
    "vault": "vault 볼트 노트",
    "writer": "writer 긴 문서 초안",
    "verifier": "verifier 낸 결론 재대조",
    "handoff": "handoff 그 밖의 명령·웹·MCP 호출",
    GEMINI: "gemini 공개 유튜브 요약·학습 노트 초안·넓은 웹 리서치 수집",
}

#: Planner prompt: split by source and leave depends_on empty so independent branches run in parallel.
FANOUT_RULE = (
    "한 갈래가 원천을 둘 이상 훑으면(로그와 DB, 채널 둘 등) 원천별 갈래로 나누고 서로 depends_on 을 비운다. "
    "앞 결과가 필요 없는 갈래는 depends_on 을 비워 한꺼번에 병렬로 돌게 한다"
)


def selectable(workers: tuple[str, ...]) -> tuple[str, ...]:
    """Default workers plus gemini, which only an explicit name list selects."""
    return (*workers, GEMINI)


#: Examples of a concrete source for lookup, analyst and probe branches; a test runs them through brief_guard.
INVESTIGATOR_SOURCE_EXAMPLES = ("src/app/channel.py:40-80", "`answer_top_level`")
SOURCE_RULE = (
    "- source 규칙 : delegate 가 lookup, analyst, probe 인 갈래의 source 는 읽을 파일 경로(알면 :줄 범위)나 "
    "백틱으로 감싼 grep 검색어로 적는다. 예 : " + ", ".join(INVESTIGATOR_SOURCE_EXAMPLES) + ". "
    "'봇 로그', '승인 장부' 같은 말만 적으면 작업자 지시문이 거부된다. 경로나 검색어를 모르면 그 갈래의 delegate 를 "
    "handoff 로 한다\n"
)

#: Planner prompt: a verification means per branch and per done_when condition; short and lite carry none.
MEANS_RULE = (
    "branch, explore 이면 갈래의 returns 에 그 결과를 확인한 수단(명령, 파일 줄, 재조회할 대상)도 적게 하고, "
    "done_when 조건마다 확인 수단을 괄호로 붙인다. lite, short 는 붙이지 않는다"
)
