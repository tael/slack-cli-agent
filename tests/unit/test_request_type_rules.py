"""One definition of the request types: the planner prompt, the main's flow note
(package or state-dir copy) and the agent-mode first line all use plan_start's rules."""

from __future__ import annotations

from pathlib import Path

from slack_cli_agent.guard import plan_agent as pa
from slack_cli_agent.guard import plan_start as ps
from slack_cli_agent.prompt.flow_sections import with_type_rules

PACKAGE_NOTE = Path(__file__).resolve().parents[2] / "src/slack_cli_agent/assets/prompts/flow_note.md"
OLD_COPY = (
    "- 유형을 위에서부터 판정한다\n"
    "  - branch : 조회·작업 단위가 둘 이상, 2-5갈래. 독립이면 병렬, 의존이면 depends_on\n"
    "  - short : 조회 0-2회, 조회 없는 작업, 단일 쓰기. 바로 처리한다\n"
    "- 갈래마다 목표를 정한다\n"
)


def test_planner_prompt_uses_the_shared_rules() -> None:
    for text in (ps.planner_prompt(False), pa.agent_prompt(delegation=True, intake=True, intake_version=2)):
        assert f"- short : {ps.SHORT_RULE}." in text
        assert f"- branch : {ps.BRANCH_RULE}." in text
        assert "사내 기록을 찾지 않아도" not in text


def test_package_flow_note_gets_the_shared_rules() -> None:
    text = with_type_rules(PACKAGE_NOTE.read_text(encoding="utf-8"))
    assert f"  - short : {ps.SHORT_RULE}." in text
    assert f"  - branch : {ps.BRANCH_RULE}." in text


def test_state_dir_copy_with_an_older_definition_is_rewritten() -> None:
    text = with_type_rules(OLD_COPY)
    assert "조회 0-2회" not in text and "둘 이상" not in text
    assert f"  - short : {ps.SHORT_RULE}." in text
    assert text.startswith("- 유형을 위에서부터 판정한다\n") and text.endswith("- 갈래마다 목표를 정한다\n")


def test_copy_without_type_lines_is_left_alone() -> None:
    note = "- 갈래마다 목표를 정한다\n"
    assert with_type_rules(note) == note


def test_first_line_carries_no_definition_of_its_own() -> None:
    assert ps.SHORT_RULE not in pa.PLANNER_FIRST_LINE
    assert "외부 조회 하나" not in pa.PLANNER_FIRST_LINE and "인사·잡담" not in pa.PLANNER_FIRST_LINE


def test_single_branch_plan_is_in_bounds() -> None:
    plan = ps.valid_plan({"type": "branch", "branches": [{"goal": "g"}]})
    assert plan is not None and "count_note" not in plan
    plan = ps.valid_plan({"type": "branch", "branches": [{"goal": str(n)} for n in range(6)]})
    assert plan is not None and plan["count_note"] == "branch:6"
