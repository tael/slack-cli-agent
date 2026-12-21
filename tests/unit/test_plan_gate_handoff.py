from __future__ import annotations

import json
from typing import Any

import pytest

from slack_cli_agent.guard import plan_start as ps
from slack_cli_agent.guard.pretool import plan_gate as pg

SKILLS = json.dumps([
    {"name": "google-calendar", "description": "캘린더"}, {"name": "slack-read", "description": "슬랙"},
])


def _plan(*branches: dict[str, Any]) -> dict[str, Any]:
    return {"type": "branch", "branches": list(branches), "done_when": ["일정 제시"]}


def _branch(goal: str, source: str, delegate: str) -> dict[str, Any]:
    return {"goal": goal, "source": source, "depends_on": [], "delegate": delegate, "returns": "목록"}


@pytest.fixture(autouse=True)
def _skills(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ps.SKILLS_ENV, SKILLS)


class TestSkillBranchGoesToAWorkerThatCanRunIt:
    def test_skill_branch_planned_for_lookup_goes_to_handoff(self) -> None:
        plan = _plan(_branch("일정", "google-calendar", "lookup"), _branch("날씨", "WebFetch", "lookup"))
        text = pg.render(plan, delegation=True, force_parallel=True)
        assert "/ 위임 : handoff" in text
        assert 'Agent(subagent_type="handoff", prompt="범위: google-calendar / 목표: 일정' in text
        assert 'Agent(subagent_type="lookup", prompt="범위: `WebFetch` / 목표: 날씨' in text

    @pytest.mark.parametrize("planned", ["slack", "analyst", "probe"])
    def test_skill_branch_goes_to_handoff_whatever_worker_was_planned(self, planned: str) -> None:
        branch = _branch("일정", "google-calendar", planned)
        assert pg.branch_delegate(branch, frozenset({"google-calendar"})) == "handoff"

    def test_slack_read_skill_goes_to_slack(self) -> None:
        plan = _plan(_branch("스레드", "slack-read", "lookup"), _branch("날씨", "WebFetch", "lookup"))
        assert 'Agent(subagent_type="slack", prompt="범위: slack-read' in pg.render(plan, True, True)

    def test_branch_without_worker_goes_to_handoff(self) -> None:
        plan = _plan(_branch("메모", "Apple Notes", "none"), _branch("날씨", "WebFetch", "lookup"))
        text = pg.render(plan, delegation=True, force_parallel=True)
        assert 'Agent(subagent_type="handoff", prompt="범위: Apple Notes' in text

    def test_planner_is_told_that_skill_branches_need_a_runner(self) -> None:
        assert "스킬" in ps.delegate_line(ps.WORKERS) and "handoff" in ps.delegate_line(ps.WORKERS)
        assert "스킬" in ps._DELEGATE_WITH_WORKERS


class TestBriefIsCompleteAndUsedAsIs:
    def test_brief_has_no_blanks_and_opens_the_skill(self) -> None:
        brief = pg.delegation_brief(_branch("일정", "google-calendar", "handoff"), frozenset({"google-calendar"}))
        assert "<" not in brief and ">" not in brief
        assert "Skill 도구로 google-calendar 스킬을 먼저 연다" in brief

    def test_non_skill_brief_has_no_skill_step(self) -> None:
        assert "Skill" not in pg.delegation_brief(_branch("날씨", "WebFetch", "lookup"), frozenset())

    def test_main_is_told_to_send_the_brief_unchanged(self) -> None:
        assert "지시문을 고치지 않고" in pg.FORCE_PARALLEL_HEAD


class TestFailedBranchIsHandedBackToAWorker:
    def test_unmet_condition_goes_back_to_a_worker_on_a_delegating_turn(self) -> None:
        text = pg.render(_plan(_branch("일정", "google-calendar", "lookup")), delegation=True)
        assert "handoff 에 다시 맡긴다" in text

    def test_without_delegation_the_main_still_checks_itself(self) -> None:
        assert "handoff" not in pg.render(_plan(_branch("일정", "google-calendar", "none")), delegation=False)

    def test_gave_up_review_tells_to_hand_back_to_a_worker(self) -> None:
        from slack_cli_agent.guard import review_rules

        assert "handoff" in review_rules.GAVE_UP_GUIDANCE
