"""A line saying what code or a PR does is not work the answer left open."""

from __future__ import annotations

import pytest

from slack_cli_agent.guard.finish_checks import Turn, deferred, left_pending
from slack_cli_agent.guard.pending_ledger import extract


def _turn(answer: str) -> Turn:
    return Turn(answer=answer, is_owner_turn=True)


@pytest.mark.parametrize(
    "answer",
    [
        "- **이어받기** (#12) : 시간이 차서 이어갈 때 끝낸 조회는 다시 안 하고 남은 일만 함 → 완수율에 영향",
        "- 완수율 : 작업을 이어받을 때 끝난 일을 반복하지 않고 남은 일만 함(#12)",
        "- 긴 작업을 이어받기 할 때 다시 계획하지 않고 남은 일부터 함 (시험 5회 평균 43초)",
        "- **끊긴 작업 바로 이어가기**(#12) : 계획을 다시 짜지 않고 남은 일만 처리해, 1회가 19초에서 8초",
        "- 자동 이어받기 때 남은 일만 하기(#12) : 시뮬레이션 5회 평균 19초",
        "- 자동 이어받기 때 재계획 없이 남은 일만 처리(#12)",
        "- PR 내용 : 재시도할 때 남은 단계만 실행함",
    ],
)
def test_described_leftover_handling_passes(answer: str) -> None:
    assert left_pending(_turn(answer)) is None
    assert extract(answer) == ()


@pytest.mark.parametrize(
    "answer",
    [
        "남은 일 : 배포 확인",
        "남은 일은 CI 통과와 머지임",
        "남은 일만 처리하면 됨 (#12)",
        "남은 작업만 해 주시면 됩니다 (#12)",
        "남은 일만 함",
        "PR 올렸고 남은 일부터 함, 다음 턴에 이어서 진행 (#12)",
        "재기동할 때 남은 일만 처리 필요",
        "남은 일만 함(#12). 남은 일 : 배포 확인",
    ],
)
def test_real_leftover_still_blocks(answer: str) -> None:
    assert left_pending(_turn(answer)) is not None


@pytest.mark.parametrize(
    "answer",
    [
        '- **불필요한 재조회 축소** (#12) : 묻지 않은 항목의 "확인 못 함" 은 다시 조회하지 않음',
        "- 완수 : 끊긴 작업을 이어갈 때 재계획·중복 조회를 안 함, 시험 평균 43초에서 31초",
        "- 변경 내용(#12) : 이미 본 파일은 다시 확인하지 않음",
        '- **안 물어본 "확인 못 함" 항목은 재조회 안 함** : 시험 2회에서 답이 각각 121초, 97초 늦어진 원인이었음',
        "- 묻지 않은 항목은 다시 조회하지 않음",
    ],
)
def test_described_skip_of_a_lookup_passes(answer: str) -> None:
    assert deferred(_turn(answer)) is None


@pytest.mark.parametrize(
    "answer",
    [
        "- 봇 상태는 확인하지 않음 (#12)",
        "- #12 의 실패 원인은 확인하지 않음",
        "- 이번 턴에는 다시 조회하지 않음 (#12)",
        "- 이어받을 때 쓰는 설정은 아직 다시 확인하지 않음",
        "- 시험할 때 본 CI 결과는 다시 조회하지 않았음",
        "- PR 체크 화면은 직접 조회하지 않음",
        "- 열린 PR 목록은 지시대로 다시 조회하지 않음 (#12)",
        "- 묻지 않은 항목은 이번에 다시 조회하지 않음",
        "- 안 물어본 것 : CI 상태는 다시 확인하지 않음",
        "- CI 상태는 재조회 안 함",
    ],
)
def test_real_skipped_lookup_still_blocks(answer: str) -> None:
    assert deferred(_turn(answer)) is not None
