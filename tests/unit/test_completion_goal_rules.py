"""Completion-type goals run to the end without an order question; short owner orders get a self-made spec."""

from __future__ import annotations

from pathlib import Path

import pytest

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.planner_workers import MEANS_RULE
from slack_cli_agent.guard import plan_start as ps
from slack_cli_agent.prompt.library import PACKAGE_DEFAULTS_DIR, PromptLibrary
from slack_cli_agent.prompt.owner_rules import COMPLETION_GOAL_RULE, INTERNAL_SPEC_RULE
from slack_cli_agent.prompt.sections import OWNER_SELF_RESOLVE, CompositionContext, GoalSection, OwnerNoteSection

SPEC_MARK = "대상, 완료 조건, 검증 증거, 보고 형식 넷"
ORDER_MARK = "임팩트가 큰 순"


def _ctx(trust: TrustLevel, *, postmortem: bool = False, channel_mode: str = "work") -> CompositionContext:
    principal = Principal(user_id="U1", channel="C1", trust=trust, is_direct_message=False)
    library = PromptLibrary(Path("/does/not/exist"))
    return CompositionContext(
        principal=principal, library=library, postmortem=postmortem, channel_mode=channel_mode,
    )


def _asset(name: str) -> str:
    return (PACKAGE_DEFAULTS_DIR / f"{name}.md").read_text(encoding="utf-8")


def test_completion_goal_rule_names_order_by_impact_and_the_ask_scope() -> None:
    text = COMPLETION_GOAL_RULE
    assert ORDER_MARK in text
    assert "머지 순서" in text
    assert "질문으로 닫지 않고" in text
    for word in ("후속 턴", "작업자", "WATCH"):
        assert word in text
    assert "삭제, 외부 발송, 비용 발생뿐" in text
    assert "마무리 질문 줄 규칙보다 우선" in text


def test_internal_spec_rule_fixes_four_items_without_extra_round_trip() -> None:
    text = INTERNAL_SPEC_RULE
    assert SPEC_MARK in text
    assert "다시 쓰는 단계도 두지 않는다" in text
    assert "소유자에게 되묻지 않고" in text


def test_owner_self_resolve_carries_both_rules() -> None:
    assert COMPLETION_GOAL_RULE in OWNER_SELF_RESOLVE
    assert INTERNAL_SPEC_RULE in OWNER_SELF_RESOLVE


def test_owner_turn_gets_the_rules_and_other_turns_do_not() -> None:
    owner = OwnerNoteSection().render(_ctx(TrustLevel.OWNER))
    assert ORDER_MARK in owner and SPEC_MARK in owner
    assert ORDER_MARK not in OwnerNoteSection().render(_ctx(TrustLevel.GENERAL))
    aside = OwnerNoteSection().render(_ctx(TrustLevel.OWNER, postmortem=True))
    assert ORDER_MARK not in aside and SPEC_MARK not in aside


def test_goal_note_has_both_clauses_and_chat_turns_skip_it() -> None:
    text = GoalSection().render(_ctx(TrustLevel.GENERAL))
    assert "대상, 완료 조건, 검증 증거" in text
    assert "순서 질문으로 답을 끝내지 않고" in text
    assert GoalSection().applies_to(_ctx(TrustLevel.GENERAL, channel_mode="chat")) is False


def test_closing_question_rule_excepts_completion_goal_reports() -> None:
    text = _asset("slack_format_rich")
    assert "완료형 목표" in text
    assert "머지 순서를 묻는 질문으로 끝내지 않는다" in text
    assert "완료형 목표" not in _asset("slack_format_plain")


@pytest.mark.parametrize("delegation", [False, True])
def test_planner_asks_a_verification_means_per_branch_and_condition(delegation: bool) -> None:
    text = ps.planner_prompt(delegation)
    assert MEANS_RULE in text
    assert "returns 에 그 결과를 확인한 수단" in text
    assert "done_when 조건마다 확인 수단" in text


def test_planner_means_rule_leaves_short_and_lite_unchanged() -> None:
    assert "branch, explore 이면" in MEANS_RULE
    assert "lite, short 는 붙이지 않는다" in MEANS_RULE
    text = ps.planner_prompt(False)
    assert "short 이면 빈 배열이다" in text
    assert "branches 는 0-1개다" in text
