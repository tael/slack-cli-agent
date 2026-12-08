from __future__ import annotations

from slack_cli_agent.guard.finish_review import (
    ToolCall,
    Turn,
    decide,
    default_registry,
    unable_unlooked,
)

#: #: This turn never called a tool.
ORIGINAL = "프로필 교체 확인함. 새 이미지는 직접 볼 수 없어 평가는 못 함.\n[[NOWATCH]]"

ONE_CALL = (ToolCall(name="Bash", input={"command": "curl -s -o /tmp/p.png https://example"}, result="ok"),)


def test_zero_original_text_calls_is_caught() -> None:
    assert unable_unlooked(Turn(answer=ORIGINAL)) == "볼 수 없"


def test_zero_original_text_calls_is_blocked_by_decide() -> None:
    decision = decide(Turn(answer=ORIGINAL))
    assert decision.action == "block"
    assert "unable_unlooked" in [f.name for f in decision.findings]


def test_one_original_text_call_passes() -> None:
    assert unable_unlooked(Turn(answer=ORIGINAL, tool_calls=ONE_CALL)) is None
    decision = decide(Turn(answer=ORIGINAL, tool_calls=ONE_CALL))
    assert "unable_unlooked" not in [f.name for f in decision.findings]


def test_it_catches_it_even_when_the_sentence_pattern_changes() -> None:
    for answer in (
        "첨부 내용은 알 수 없음.",
        "그 이미지는 보지 못해서 평가는 어려움.",
        "새 프로필은 확인할 수 없었음.",
        "화면은 못 봄.",
        "평가는 못 했음.",
        "본문 확인 불가.",
    ):
        assert unable_unlooked(Turn(answer=answer)), answer


def test_passes_if_no_impossibility_claim() -> None:
    assert unable_unlooked(Turn(answer="프로필 교체 확인함. 연두색 몸통 캐릭터임.")) is None


def test_quote_and_silence_pass() -> None:
    assert unable_unlooked(Turn(answer='지적 원문 : "볼 수 없어 평가는 못 함" 을 고침.')) is None
    assert unable_unlooked(Turn(answer="[[침묵]]")) is None


def test_is_registered_in_common_rules() -> None:
    assert "unable_unlooked" in default_registry.names()
