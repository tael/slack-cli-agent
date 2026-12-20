"""GoalSection and the prompt wording that orders "check first, report only when blocked"."""

from __future__ import annotations

from pathlib import Path

import pytest

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.prompt.library import PACKAGE_DEFAULTS_DIR, PromptLibrary
from slack_cli_agent.prompt.sections import CompositionContext, GoalSection

_PRINCIPAL = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)


def _ctx(**overrides: object) -> CompositionContext:
    base: dict[str, object] = {"principal": _PRINCIPAL, "library": PromptLibrary(Path("/does/not/exist"))}
    base.update(overrides)
    return CompositionContext(**base)  # type: ignore[arg-type]


def _asset(name: str) -> str:
    return (PACKAGE_DEFAULTS_DIR / f"{name}.md").read_text(encoding="utf-8")


class TestGoalSection:
    def test_applies_to_owner_and_other_speakers(self):
        assert GoalSection().applies_to(_ctx()) is True
        owner = Principal(user_id="U0", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)
        assert GoalSection().applies_to(_ctx(principal=owner)) is True

    def test_skipped_in_chat_and_look_back_turns(self):
        assert GoalSection().applies_to(_ctx(channel_mode="chat")) is False
        for flag in ("postmortem", "debug_trace", "format_review"):
            assert GoalSection().applies_to(_ctx(**{flag: True})) is False

    def test_names_goal_and_same_turn_completion(self):
        text = GoalSection().render(_ctx())

        assert "스레드의 최종 목표" in text
        assert "같은 턴에" in text
        for word in ("배경", "목표", "기대효과", "검증방법"):
            assert word in text
        assert "답에 적지 않는다" in text

    def test_forbids_deferral_endings(self):
        text = GoalSection().render(_ctx())

        for phrase in ("확인해 볼까요", "진행할까요", "아직 확인하지 않았습니다"):
            assert phrase in text

    def test_keeps_the_approval_exception(self):
        text = GoalSection().render(_ctx())

        for word in ("삭제", "외부 발송", "비용", "운영 변경", "명시 승인 단계", "[[ASK]]"):
            assert word in text

    def test_is_part_of_every_bot_prompt(self):
        from slack_cli_agent.core.wiring import prompt

        source = Path(prompt.__file__).read_text(encoding="utf-8")

        assert "GoalSection()," in source


class TestCheckFirstOrder:
    @pytest.mark.parametrize("name", ["prompt_default", "prompt_private"])
    def test_lookup_failure_is_retried_before_it_is_reported(self, name: str):
        text = _asset(name)

        assert "모든 경로가 막혔을 때만 실패 사실을 명시한다" in text
        assert "추정값이나 대체 데이터를 사용하지 않는다" in text

    @pytest.mark.parametrize("name", ["slack_format_rich", "slack_format_plain"])
    def test_unconfirmed_mark_comes_after_a_lookup(self, name: str):
        text = _asset(name)

        assert "먼저 직접 조회해 확정한다" in text
        assert "확인되지 않았다" in text

    def test_card_syntax_is_taught_in_the_rich_prompt_only(self):
        assert ":::card 제목 | 부제" in _asset("slack_format_rich")
        assert ":::card" not in _asset("slack_format_plain")

    def test_never_disclose_tries_other_paths_first(self):
        text = _asset("never_disclose")

        assert "모든 경로가 막혔을 때만 확인되지 않았다고만 답한다" in text
        assert "조회하지 못한 이유를 환경 문제로 설명하지 않는다" in text

    def test_watch_note_no_longer_asks_for_a_new_request(self):
        text = _asset("watch_note")

        assert "재문의를 요청한다" not in text
        assert "이 턴에 조회해 끝낸다" in text

    def test_ask_note_limits_the_wait_to_approval_work(self):
        text = _asset("ask_note")

        assert "기본 말투다" not in text
        for word in ("삭제", "외부 발송", "비용", "운영 변경", "명시 승인 단계"):
            assert word in text
        assert "조회, 확인, 되돌릴 수 있는 다음 단계는 묻지 않고 실행한다" in text
