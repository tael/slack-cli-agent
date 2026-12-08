"""Whether the Stop hook blocks a reply that names a specific person as the turn's subject."""

from __future__ import annotations

from slack_cli_agent.guard.finish_review import Turn, default_registry, named_turn


def _turn(answer: str) -> Turn:
    return Turn(answer=answer)


def test_catches_turn_addressed_by_name_with_honorific() -> None:
    assert named_turn(_turn("그 턴은 홍길동님 턴이었고 권한도 전권이었습니다.")) == "홍길동님 턴"


def test_catches_name_honorific_turn_written_without_space() -> None:
    assert named_turn(_turn("이종선님턴에는 Bash 가 없음")) == "이종선님턴"


def test_owner_turn_passes() -> None:
    assert named_turn(_turn("그 턴은 오너 턴이었고 요청자 턴과 다릅니다.")) is None


def test_a_quote_inside_quotation_marks_passes() -> None:
    assert named_turn(_turn('지적 원문 : "오너 턴" 이 아니고 오너 턴')) is None


def test_is_registered_in_common_rules() -> None:
    assert "named_turn" in default_registry.names()


def test_also_catches_an_owner_name_turn_without_a_honorific() -> None:
    env = {"OWNER_NAME": "홍길동"}
    assert named_turn(_turn("구치파치 위임은 홍길동 턴에서만 붙는다."), env) == "홍길동 턴"
    assert named_turn(_turn("홍길동 본인 턴에만 붙는다."), env) == "홍길동 본인 턴"
    assert named_turn(_turn("홍길동이 아닌 사람의 턴에는 없다."), env) == "홍길동이 아닌 사람의 턴"


def test_without_owner_name_only_honorific_rule_is_used() -> None:
    assert named_turn(_turn("홍길동 턴에서만 붙는다."), {}) is None
    assert named_turn(_turn("오너 턴입니다."), {"OWNER_NAME": "홍길동"}) is None
