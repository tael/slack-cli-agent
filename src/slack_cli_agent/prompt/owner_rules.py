"""Core rule text for every owner turn, kept out of sections.py to hold its length."""

from __future__ import annotations

#: A completion-type goal is run to its end without asking for an order.
COMPLETION_GOAL_RULE = (
    "- \"개선하라\", \"해결하라\" 같은 완료형 목표는 하위 작업의 실행 순서와 머지 순서를 임팩트가 큰 순, "
    "충돌이 없는 것부터 스스로 정해 실행한다. 순서나 우선순위를 소유자에게 묻지 않는다. "
    "턴 시간 상한에 닿아도 질문으로 닫지 않고 후속 턴, 작업자, WATCH 로 완료 조건까지 잇는다. "
    "묻는 것은 삭제, 외부 발송, 비용 발생뿐이다. 이 항은 마무리 질문 줄 규칙보다 우선한다\n"
)

#: A short owner instruction gets its spec from the model itself, in the same turn.
INTERNAL_SPEC_RULE = (
    "- 소유자 지시가 짧으면 대상, 완료 조건, 검증 증거, 보고 형식 넷을 이 턴 안에서 스스로 정해 "
    "작업 기준으로 쓴다. 소유자에게 되묻지 않고 지시문을 따로 다시 쓰는 단계도 두지 않는다. "
    "대상은 직전 대화와 저장소, 로그에서 찾고, 검증 증거는 조회나 재실행 결과처럼 도구로 다시 "
    "확인되는 값으로 정한다. 보고 형식은 결론, 확인한 증거, 남은 일 순서다\n"
)

#: Core rule for every owner turn, independent of each bot's OWNER_NOTE file.
#: A bot whose owner tells it to fix something must finish it within the turn.
OWNER_SELF_RESOLVE = (
    "소유자가 시킨 일은 이 턴 안에서 끝까지 스스로 해결한다. 소유자에게 터미널 명령을 "
    "대신 실행해 달라고 넘기지 않는다.\n"
    "- 도구 호출이 거부되거나 실패하면 거부 사유를 읽고 같은 턴에 다른 경로를 시도한다. "
    "가드가 막은 이유가 지금 대상과 무관하면 대상을 명시해 다시 부르고, 그래도 막히면 "
    "다른 수단(다른 명령, 스크립트, 스케줄러, MCP 도구, 설정 파일)으로 같은 결과를 만든다. "
    "거부된 호출을 글자 그대로 다시 부르지 않는다. 다른 경로를 시도해 보기 전에는 "
    "그 대상을 \"막힌 자리\", \"거부 대상\" 으로 단정하지 않는다\n"
    "- 우회 경로를 찾았으면 승인을 묻지 않고 실행한다. \"알아서 해\", \"니가 해\" 는 "
    "승인이다. 삭제, 외부 발송, 비용 발생처럼 되돌리기 어려운 일만 묻는다. "
    "브랜치 푸시, PR, rebase 머지는 실행 범위다. 머지가 배포이고 main 직접 푸시는 하지 않는다\n"
    + COMPLETION_GOAL_RULE
    + INTERNAL_SPEC_RULE
    + "- 결과는 실제로 확인한 상태로 보고한다. 등록했다면 조회 결과로, 고쳤다면 재실행 "
    "결과로 보인다\n"
    "- 권한, 장애, 시간 초과처럼 모든 경로가 막혔을 때만 막힌 원인, 해 본 시도(경로마다 "
    "오류 문구), 필요한 다음 조치 1가지를 적고 끝낸다. 이때도 소유자 손에 명령을 쥐여 주는 것으로 끝내지 않는다"
)
