"""Split knowledge docs into always-loaded ones and ones selected by request words.

Request-selected docs early in the system prompt make the prefix differ per request even in one
channel, which defeats the prompt cache.
"""

from __future__ import annotations

from pathlib import Path

from slack_cli_agent.prompt.knowledge import (
    KNOWLEDGE_FIXED,
    KNOWLEDGE_SELECTED,
    KnowledgeLoader,
)


def _loader(tmp_path: Path) -> KnowledgeLoader:
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    (knowledge / "_common.md").write_text("공통 지식 원문", encoding="utf-8")
    (knowledge / "_airflow.md").write_text(
        "<!-- when: 에어플로우 -->\n에어플로우 지식 원문", encoding="utf-8",
    )
    (knowledge / "_metabase.md").write_text(
        "<!-- when: 메타베이스 -->\n메타베이스 지식 원문", encoding="utf-8",
    )
    (knowledge / "general.md").write_text("채널 지식 원문", encoding="utf-8")
    return KnowledgeLoader(tmp_path / "PERSONA.md", knowledge)


def test_the_always_loaded_portion_is_the_same_regardless_of_request_words(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    a, _ = loader.knowledge_selection("general", "에어플로우 봐줘", part=KNOWLEDGE_FIXED)
    b, _ = loader.knowledge_selection("general", "메타베이스 봐줘", part=KNOWLEDGE_FIXED)
    c, _ = loader.knowledge_selection("general", "", part=KNOWLEDGE_FIXED)
    assert a == b == c
    assert "공통 지식 원문" in a and "채널 지식 원문" in a
    assert "에어플로우 지식 원문" not in a and "메타베이스 지식 원문" not in a


def test_chosen_portion_gets_chosen_document_and_unchosen_list(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    text, _ = loader.knowledge_selection("general", "에어플로우 봐줘", part=KNOWLEDGE_SELECTED)
    assert "에어플로우 지식 원문" in text
    assert "메타베이스 지식 원문" not in text
    assert str(tmp_path / "knowledge" / "_metabase.md") in text
    assert "공통 지식 원문" not in text


def test_combining_the_two_portions_loads_the_same_document_as_the_old_whole(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    whole, _ = loader.knowledge_selection("general", "에어플로우 봐줘")
    fixed, _ = loader.knowledge_selection("general", "에어플로우 봐줘", part=KNOWLEDGE_FIXED)
    picked, _ = loader.knowledge_selection("general", "에어플로우 봐줘", part=KNOWLEDGE_SELECTED)
    for chunk in whole.split("\n\n"):
        assert chunk in fixed or chunk in picked


def test_a_document_designated_as_an_always_loaded_skill_is_part_of_the_always_loaded_portion(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    loader = KnowledgeLoader(
        tmp_path / "PERSONA.md", tmp_path / "knowledge", always_skills=("metabase",),
    )
    fixed, _ = loader.knowledge_selection("general", "", part=KNOWLEDGE_FIXED)
    assert "메타베이스 지식 원문" in fixed


def test_counts_as_missing_only_that_portion_document_if_upper_bound_is_0(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    text, omitted = loader.knowledge_selection(
        "general", "에어플로우", budget=0, part=KNOWLEDGE_SELECTED,
    )
    assert text == ""
    assert [d.path.name for d in omitted] == ["_airflow.md"]
