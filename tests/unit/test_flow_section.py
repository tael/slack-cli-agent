"""The flow section of the instructions and the removal of a plan block from the answer."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.auth.principal import Principal, TrustLevel, TurnTier
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.markers import strip_control_tags, strip_plan_blocks
from slack_cli_agent.guard.pretool import serial_read_guard as srg
from slack_cli_agent.prompt.flow_sections import FlowSection
from slack_cli_agent.prompt.library import PromptLibrary
from slack_cli_agent.prompt.sections import (
    FLOW_TIERS,
    CompositionContext,
    flow_applies,
)

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
_PRINCIPAL = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)


def _ctx(**overrides: Any) -> CompositionContext:
    base = CompositionContext(
        principal=_PRINCIPAL, library=PromptLibrary(Path("/does/not/exist")), turn_tier=TurnTier.OWNER.value,
    )
    return replace(base, **overrides)


class TestFlowSection:
    @pytest.mark.parametrize("tier", ["owner_trusted", "owner", "delegated", "operator", "operator_full"])
    def test_agent_included_in_opened_tier(self, tier: str) -> None:
        assert FlowSection().applies_to(_ctx(turn_tier=tier)) is True

    @pytest.mark.parametrize("tier", ["read", "bot", "airflow", "readonly", ""])
    def test_agent_absent_in_closed_tier(self, tier: str) -> None:
        assert FlowSection().applies_to(_ctx(turn_tier=tier)) is False

    @pytest.mark.parametrize("flag", ["postmortem", "debug_trace", "format_review", "watch_check"])
    def test_absent_in_the_review_turn(self, flag: str) -> None:
        assert FlowSection().applies_to(_ctx(**{flag: True})) is False

    def test_not_in_chat_channel(self) -> None:
        assert FlowSection().applies_to(_ctx(chat_level="active")) is False
        assert FlowSection().applies_to(_ctx(channel_mode="chat")) is False

    def test_absent_when_the_profile_turns_it_off(self) -> None:
        assert FlowSection(enabled=False).applies_to(_ctx()) is False

    def test_profile_config_default_is_on(self) -> None:
        settings = RuntimeSettings()
        assert settings.plan_flow is True
        assert settings.plan_gate_responses == 3
        assert RuntimeSettings().override({"plan_flow": False}).plan_flow is False

    def test_contains_five_steps_plan_form_and_delegation(self) -> None:
        text = FlowSection().render(_ctx(delegation=True))
        for word in (
            "1. 재해석", "2. 플랜과 도구 결정", "3. 병렬 실행", "4. 결과 검증", "5. 응답 검증",
            "short", "branch", "explore",
        ):
            assert word in text
        assert "[작업 순서]" in text and "[계획 갱신]" in text
        assert "계획 확인 훅이 호출을 거부한다" not in text
        assert "갈래는 1-5개" in text
        assert 'Agent(subagent_type="lookup")' in text
        assert 'Agent(subagent_type="analyst")' in text
        for item in ("범위", "목표", "금지 조건", "반환 형식"):
            assert item in text

    def test_60_lines_or_fewer(self) -> None:
        assert len(FlowSection().render(_ctx(delegation=True)).splitlines()) <= 60

    def test_tier_set_and_verdict_are_the_same(self) -> None:
        assert {"owner", "operator", "delegated"} <= set(FLOW_TIERS)
        assert flow_applies("owner", chat=False) is True
        assert flow_applies("owner", chat=True) is False
        assert flow_applies("read", chat=False) is False






_PARALLEL_PLAN = {
    "type": "explore",
    "branches": [
        {"goal": "환율", "source": "open.er-api.com", "depends_on": [], "delegate": "lookup", "returns": "수치"},
        {"goal": "메모 검색", "source": "Apple Notes", "depends_on": [], "delegate": "analyst", "returns": "목록"},
        {"goal": "요약", "source": "앞 결과", "depends_on": [1, 2], "delegate": "lookup", "returns": "문단"},
        {"goal": "일정", "source": "캘린더", "depends_on": [], "delegate": "none", "returns": "목록"},
    ],
}


def test_consecutive_lookup_rejection_phrase_guides_plan_update_and_delegation() -> None:
    reason = srg.build_reason(6, delegation=True)
    assert reason.startswith(srg.MARKER)
    assert "[계획 갱신]" in reason
    assert 'Agent(subagent_type="lookup")' in reason
    assert "같은 호출을 그대로 다시 불러라" in reason




class TestPlanBlockStrip:
    def test_strips_plan_block_from_final_body(self) -> None:
        body = "[계획]\n1. 목표 : a / 원천 : b\n2. 목표 : c\n\n결론 : 3건이다."
        text, dropped = strip_control_tags(body)
        assert text == "결론 : 3건이다."
        assert dropped == ["[계획]"]

    def test_also_strips_plan_update_block(self) -> None:
        text, dropped = strip_plan_blocks("앞 문단\n[계획 갱신]\n- 3. 목표 : x\n뒷 문단")
        assert text == "앞 문단\n뒷 문단"
        assert dropped == ["[계획 갱신]"]

    def test_example_in_code_block_is_kept(self) -> None:
        body = "형식 예시\n```\n[계획]\n1. 목표 : x\n```"
        assert strip_control_tags(body) == (body, [])

    def test_a_mention_inside_a_sentence_is_kept(self) -> None:
        body = "계획 블록은 `[계획]` 으로 시작한다."
        assert strip_control_tags(body) == (body, [])

    def test_stripped_together_with_other_markers(self) -> None:
        text, dropped = strip_control_tags("[계획]\n1. a\n본문\n[[ASK]]")
        assert text == "본문"
        assert dropped == ["[계획]", "[[ASK]]"]
