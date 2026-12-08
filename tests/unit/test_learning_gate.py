from __future__ import annotations

import json
from pathlib import Path

import pytest

from slack_cli_agent.learning.gate import (
    CarryStore,
    GatePolicy,
    LearningGate,
    count_entries,
    has_correction_signal,
)


def entry(question: str, answer: str = "알겠습니다", stamp: str = "10:00") -> str:
    return (
        f"\n## {stamp} KST · 성공\n\n- 질문자 : U1\n- 스레드 : 1.1\n- 소요 : 1.0초, 1턴\n\n"
        f"### 질문\n\n{question}\n\n### 응답\n\n{answer}\n"
    )


def make_gate(min_entries: int = 3, max_days: int = 7) -> LearningGate:
    return LearningGate(GatePolicy(min_entries=min_entries, max_defer_days=max_days))


class TestEntryAndSignal:
    def test_record_count_is_header_count(self) -> None:
        text = entry("가") + entry("나") + entry("다")
        assert count_entries(text) == 3
        assert count_entries("") == 0

    def test_a_correction_expression_in_a_question_is_seen_as_a_signal(self) -> None:
        assert has_correction_signal(entry("아니다. 그건 잘못 알고 있다"))
        assert has_correction_signal(entry("이 말은 하지마"))

    def test_same_expression_inside_response_is_not_a_signal(self) -> None:
        assert not has_correction_signal(entry("시각 알려줘", answer="아니요, 잘못된 값입니다"))

    def test_common_request_words_are_not_a_signal(self) -> None:
        assert not has_correction_signal(entry("다시 한 번 왜 그런지 알려줘"))


class TestDecide:
    def test_carries_over_when_records_are_few_and_no_signal(self) -> None:
        decision = make_gate().decide(day="2026-11-15", carried_days=(), entries=2, signal=False)
        assert decision.analyze is False
        assert "2건" in decision.reason

    def test_with_a_correction_signal_analysis_runs_regardless_of_volume(self) -> None:
        decision = make_gate().decide(day="2026-11-15", carried_days=(), entries=1, signal=True)
        assert decision.analyze is True
        assert "정정 신호" in decision.reason

    def test_analyzes_when_the_accumulated_amount_reaches_the_baseline(self) -> None:
        decision = make_gate().decide(
            day="2026-11-15", carried_days=("2026-11-14",), entries=3, signal=False,
        )
        assert decision.analyze is True

    def test_analyzes_after_max_interval_regardless_of_amount(self) -> None:
        gate = make_gate(max_days=7)
        assert gate.decide(
            day="2026-11-15", carried_days=("2026-11-09",), entries=1, signal=False,
        ).analyze is False
        late = gate.decide(day="2026-11-15", carried_days=("2026-11-08",), entries=1, signal=False)
        assert late.analyze is True
        assert "7일" in late.reason

    def test_baseline_of_1_equals_gate_being_off(self) -> None:
        assert make_gate(min_entries=1).decide(
            day="2026-11-15", carried_days=(), entries=1, signal=False,
        ).analyze is True

    def test_max_carryover_days_below_1_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            GatePolicy(min_entries=3, max_defer_days=0)

    def test_finds_carryover_channels_whose_deadline_has_arrived(self) -> None:
        gate = make_gate(max_days=7)
        carry = {"a": ("2026-11-08",), "b": ("2026-11-12",), "c": ("2026-11-15",)}
        assert gate.due_channels("2026-11-15", carry) == {"a"}


class TestCarryStore:
    def test_adds_and_removes(self, tmp_path: Path) -> None:
        store = CarryStore(tmp_path / "carry.json")
        store.add("a", "2026-11-13")
        store.add("a", "2026-11-14")
        store.add("b", "2026-11-14")
        assert store.load() == {"a": ("2026-11-13", "2026-11-14"), "b": ("2026-11-14",)}
        store.clear("a", ("2026-11-13", "2026-11-14"))
        assert store.load() == {"b": ("2026-11-14",)}

    def test_missing_file_is_empty(self, tmp_path: Path) -> None:
        assert CarryStore(tmp_path / "none.json").load() == {}

    def test_a_broken_file_is_set_aside_and_started_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "carry.json"
        path.write_text("{깨짐", encoding="utf-8")
        assert CarryStore(path).load() == {}
        assert (tmp_path / "carry.json.corrupt").read_text(encoding="utf-8") == "{깨짐"
        assert not path.exists()

    def test_the_stored_form_is_a_json_dict(self, tmp_path: Path) -> None:
        path = tmp_path / "carry.json"
        CarryStore(path).add("a", "2026-11-14")
        assert json.loads(path.read_text(encoding="utf-8")) == {"a": ["2026-11-14"]}
