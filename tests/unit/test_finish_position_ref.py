from __future__ import annotations

from pathlib import Path

import pytest

from slack_cli_agent.guard.finish_review import Turn, default_registry, position_ref


def _hit(answer: str) -> str | None:
    return position_ref(Turn(answer=answer))


def test_the_row_number_of_the_pre_submission_question_is_captured() -> None:
    hit = _hit("**제출 전에 55행 괄호 문구를 고칠지 정해 주세요.**")
    assert hit is not None
    assert "55행" in hit


def test_catches_a_quoted_citation_after_a_row_number() -> None:
    hit = _hit('- **구치파치 괄호 문구가 거꾸로 읽힐 수 있음**: 55행 "로그 시작이..." 은 ...')
    assert hit is not None
    assert "55행" in hit


def test_catches_a_request_to_report_per_row_number() -> None:
    hit = _hit("확인만 하면 되는 6행은 틀린 것만, 나머지 7행은 행 번호별로 알려 주시면 페이지에 반영하겠습니다.")
    assert hit is not None


def test_catches_item_code_questions() -> None:
    hit = _hit("B5, G8 지금 시작할까요?")
    assert hit is not None
    assert "B5" in hit


@pytest.mark.parametrize("text", ["55-75행 문구", "55~75줄 내용", "12줄 문장", "3행의 표현"])
def test_a_range_and_a_line_are_also_caught_when_the_target_noun_follows(text: str) -> None:
    assert _hit(text) is not None


def test_catches_multiple_row_number_deletion_question() -> None:
    assert _hit("302·304행 중복도 지금 삭제할까요?") is not None


def test_catches_line_number_before_ask_tag() -> None:
    assert _hit("7번 항목은 그대로 둡니다\n[[ASK]]") is not None


def test_matched_phrase_is_at_most_60_chars() -> None:
    hit = _hit("55행 " + "가" * 100 + " 어떻게 할까요?")
    assert hit is None or len(hit) <= 60


@pytest.mark.parametrize(
    "text",
    [
        "MASTER_ORDER_V13 은 1행 1오더의 정산 통합 테이블임",
        "383행이 나옴",
        "1,408,817행을 백필함",
        "310행과 시트 312행의 차이",
        "Q3 Objective2 과제임",
        "S3 경로에 올림",
        "```\n55행 문구\n```",
        '"55행" 처럼 묻지 않음',
        "> 55행 괄호 문구를 고칠까요?",
        "[[ASK]]",
        "EC2 를 켜 둘까요?",
        "**fable 안대로 107줄 → 약 35줄로 정리하고 PR 로 올릴까요?**",
        "**13행 모두 확정해 주세요.**",
        "**2번 표 13행은 전부 확정해 주세요.**",
        "**107행 → 35행으로 줄일까요?**",
    ],
)
def test_non_position_number_passes(text: str) -> None:
    assert _hit(text) is None


def test_a_quote_after_a_line_number_inside_quotation_marks_is_ignored() -> None:
    assert _hit("지적은 '55행 \"로그\"' 였음") is None


@pytest.mark.parametrize(
    "text",
    [
        "[B8. DAG 온보딩 가이드](https://x) 진행할까요?",
        "G7 마메치 구조 설명 진행할까요?",
        "**C5 라이더 취소 오더 누락 배경 기록**임",
        "## 다음 항목 : D3 gitops-cli-user 키 교체",
        "**B5 처리 결과**",
        '2번 표 13행은 전부 "초안" 표시로 남아 있음',
        "## 초안이 맞는지 확인만 하면 되는 6행",
        "13행 기준 **직접은 8행",
    ],
)
def test_code_with_a_title_and_the_row_count_pass(text: str) -> None:
    assert _hit(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "B5·G7 노션 초안 검토 부탁드립니다",
        "G4, H6, G8 항목에서 진행할까요?",
        "B5 초안 검토, F8 Jira 41건 재지정 부탁드립니다",
        "55행 괄호 문구를 고칠까요?",
        "제출 전에 55행 괄호 문구를 고칠지 정해 주세요.",
        "190행을 문장 안 굵게 기준으로 맞춤",
        "번호로 알려 주세요",
        "항목 번호별로 답해 주세요",
    ],
)
def test_code_listing_and_location_reply_request_is_blocked(text: str) -> None:
    assert _hit(text) is not None


# Known limit: the code list and the question sit on separate lines, so neither line blocks.
def test_known_limit_code_listing_and_question_on_different_lines_passes() -> None:
    assert _hit("- **G1** : 재발급 여부, 만료일 정리\n**6건 지금 시작할까요?**") is None


def test_is_registered_in_common_rules() -> None:
    assert "position_ref" in default_registry.names()


# Covers a miss where an item code followed by a particle slipped past the word boundary, and false positives on
# priority, paper-size and version tokens.
@pytest.mark.parametrize("answer", ["**B5를 고칠까요?**", "**G8은 어떻게 할까요?**", "I3 다음으로 진행할까요?"])
def test_item_code_with_particle_blocks(answer: str) -> None:
    from slack_cli_agent.guard.finish_review import Turn, position_ref

    assert position_ref(Turn(answer=answer)) is not None


@pytest.mark.parametrize(
    "answer",
    [
        "2행 3열 표로 만들까요?",
        "EC2 를 재시작할까요?",
    ],
)
def test_common_tokens_pass(answer: str) -> None:
    from slack_cli_agent.guard.finish_review import Turn, position_ref

    assert position_ref(Turn(answer=answer)) is None


_ORG_NOT_ITEM_CODES = "# 항목이 아니라 이름인 코드\nS3\nQ[1-4]\nH[12]\nW\\d+\nK8\nP[0-4]\nA[3-5]\nV\\d+\n"
_ORG_CODE_QUESTIONS = [
    "S3 에 올릴까요?",
    "Q1-Q4 를 비교할까요?",
    "K8 로 갈까요?",
    "H1, H2 를 나눌까요?",
    "P1 장애로 분류할까요?",
    "A4 용지로 뽑을까요?",
    "V13 테이블로 볼까요?",
]


def _org_env(tmp_path: Path, body: str = _ORG_NOT_ITEM_CODES) -> dict[str, str]:
    (tmp_path / "not_item_codes.txt").write_text(body, encoding="utf-8")
    return {"SCA_STATE_DIR": str(tmp_path)}


@pytest.mark.parametrize("answer", _ORG_CODE_QUESTIONS)
def test_registered_name_code_in_state_directory_passes(answer: str, tmp_path: Path) -> None:
    assert position_ref(Turn(answer=answer), _org_env(tmp_path)) is None


@pytest.mark.parametrize("answer", _ORG_CODE_QUESTIONS)
def test_without_a_registration_file_the_code_is_seen_as_the_item(answer: str, tmp_path: Path) -> None:
    assert position_ref(Turn(answer=answer), {}) is not None
    assert position_ref(Turn(answer=answer), {"SCA_STATE_DIR": str(tmp_path)}) is not None


def test_item_codes_outside_the_registered_code_are_caught_as_is(tmp_path: Path) -> None:
    assert position_ref(Turn(answer="B5, G8 지금 시작할까요?"), _org_env(tmp_path)) is not None


def test_lines_that_are_not_regex_are_skipped(tmp_path: Path) -> None:
    env = _org_env(tmp_path, "S3\n[\nK8\n")
    assert position_ref(Turn(answer="S3 에 올릴까요?"), env) is None
    assert position_ref(Turn(answer="K8 로 갈까요?"), env) is None
