"""`when:` words match whole eojeol (with particles and endings), not any substring."""

from __future__ import annotations

import pytest

from slack_cli_agent.prompt.trigger_match import any_trigger_matches, trigger_matches


def hit(trigger: str, request: str) -> bool:
    return any_trigger_matches([trigger], request.lower())


@pytest.mark.parametrize(("trigger", "request_text", "expected"), [
    ("저장", "저장소 정리", False),
    ("정리", "저장소 정리", True),
    ("진단", "진단해줘", True),
    ("진단", "자가진단", False),
    ("진단", "진단을 해줘", True),
    ("진단", "문제 진단했어요", True),
    ("진단", "진단, 부탁", True),
    ("저장", "저장은 어디에?", True),
    ("저장", "저장소에서 찾아", False),
    ("설치", "설치본 확인", False),
    ("찾아", "찾아줘", True),
    ("찾아", "찾아봐", True),
    ("찾아", "찾아서 알려줘", True),
    ("실패", "실패하면 알려줘", True),
    ("조사", "조사해봐", True),
    ("저장", "저장소", False),
    ("저장", "저장된 파일", False),
    ("설치", "설치본", False),
    ("진단", "정밀진단", False),
])
def test_korean_trigger_opens_eojeol_with_allowed_tail(trigger: str, request_text: str, expected: bool) -> None:
    assert hit(trigger, request_text) is expected


@pytest.mark.parametrize(("request_text", "expected"), [
    ("find the file", True),
    ("safind 실행", False),
    ("find, please", True),
    ("find를 써줘", True),
    ("finder 열어", False),
])
def test_ascii_trigger_needs_word_boundary(request_text: str, expected: bool) -> None:
    assert hit("find", request_text) is expected


def test_trigger_with_space_is_plain_substring() -> None:
    assert trigger_matches("노트 절차", "새 노트 절차서를 보여줘")
    assert not trigger_matches("노트 절차", "노트절차")


def test_empty_trigger_never_matches() -> None:
    assert not hit("", "아무 말")


def test_any_of_several_triggers() -> None:
    assert any_trigger_matches(["저장", "정리"], "저장소 정리")
    assert not any_trigger_matches(["저장", "진단"], "저장소 정리")
