"""The flow note, package or state-dir copy, carries one definition of the request types."""

from __future__ import annotations

from pathlib import Path

from slack_cli_agent.prompt.flow_sections import BRANCH_RULE, SHORT_RULE, with_type_rules

PACKAGE_NOTE = Path(__file__).resolve().parents[2] / "src/slack_cli_agent/assets/prompts/flow_note.md"
OLD_COPY = (
    "- 유형을 위에서부터 판정한다\n"
    "  - branch : 조회·작업 단위가 둘 이상, 2-5갈래. 독립이면 병렬, 의존이면 depends_on\n"
    "  - short : 조회 0-2회, 조회 없는 작업, 단일 쓰기. 바로 처리한다\n"
    "- 갈래마다 목표를 정한다\n"
)


def test_package_flow_note_gets_the_shared_rules() -> None:
    text = with_type_rules(PACKAGE_NOTE.read_text(encoding="utf-8"))
    assert f"  - short : {SHORT_RULE}." in text
    assert f"  - branch : {BRANCH_RULE}." in text


def test_state_dir_copy_with_an_older_definition_is_rewritten() -> None:
    text = with_type_rules(OLD_COPY)
    assert "조회 0-2회" not in text and "둘 이상" not in text
    assert f"  - short : {SHORT_RULE}." in text
    assert text.startswith("- 유형을 위에서부터 판정한다\n") and text.endswith("- 갈래마다 목표를 정한다\n")


def test_copy_without_type_lines_is_left_alone() -> None:
    note = "- 갈래마다 목표를 정한다\n"
    assert with_type_rules(note) == note
