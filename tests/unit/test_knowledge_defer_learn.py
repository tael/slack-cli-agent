from pathlib import Path

from slack_cli_agent.learning.apply import LearningApplier
from slack_cli_agent.learning.proposal import LearningProposal
from slack_cli_agent.prompt.knowledge import (
    KNOWLEDGE_CHANNEL,
    KNOWLEDGE_FIXED_COMMON,
    KnowledgeLoader,
)


def _loader(tmp_path: Path, **kw) -> KnowledgeLoader:
    k = tmp_path / "knowledge"
    k.mkdir()
    (k / "_rules.md").write_text(
        "# 규칙\n- 늘 지킨다\n- 틀렸다 <!-- learn:2026-10-22 -->\n- 또 틀렸다 <!-- learn:2026-10-23 -->\n",
        encoding="utf-8",
    )
    (k / "ch.md").write_text("- 채널 규칙\n", encoding="utf-8")
    return KnowledgeLoader(tmp_path / "PERSONA.md", k, **kw)


def test_learn_lines_leave_the_prompt_with_a_pointer(tmp_path: Path) -> None:
    text = _loader(tmp_path).knowledge_text("ch")
    assert "늘 지킨다" in text and "채널 규칙" in text
    assert "learn:2026" not in text
    assert "학습 기록은 지침에서 뺐다" in text and "_rules.md" in text


def test_document_without_learn_lines_is_unchanged(tmp_path: Path) -> None:
    text = _loader(tmp_path).knowledge_text("ch")
    assert text.count("학습 기록") == 1


def test_flag_off_keeps_them(tmp_path: Path) -> None:
    text = _loader(tmp_path, defer_learn_lines=False).knowledge_text("ch")
    assert "learn:2026-10-22" in text


def _record_only(tmp_path: Path, stem: str) -> str:
    return (
        f"# {stem}\n\n<!-- memo -->\n## 대화에서 배운 것\n\n"
        "아무봇가 대화에서 확인한 것을 날짜와 함께 쌓는다.\n"
        "틀린 것이 보이면 그 줄을 지우면 된다.\n\n"
        f"### {stem}\n- 지난 정정 <!-- learn:2026-10-22 -->\n"
    )


def test_documents_without_body_share_one_pointer(tmp_path: Path) -> None:
    learned = tmp_path / "learned"
    learned.mkdir()
    for stem in ("_corrections", "ch"):
        (learned / f"{stem}.md").write_text(_record_only(tmp_path, stem), encoding="utf-8")
    text = _loader(tmp_path, learned_dir=learned).knowledge_text("ch")
    assert "틀린 것이 보이면" not in text and "### ch" not in text
    assert "이 채널의 지식\n\n앞에 적힌 것과 다르게 적힌 항목이 있으면 여기를 따른다.\n\n# ch" not in text
    assert str(learned / "_corrections.md") in text and str(learned / "ch.md") in text
    assert text.count("# 학습 기록만 있는 파일") == 1
    assert "'learn:'" in text
    assert "learn:2026" not in text


def test_record_only_pointer_stays_with_its_part(tmp_path: Path) -> None:
    learned = tmp_path / "learned"
    learned.mkdir()
    for stem in ("_corrections", "ch"):
        (learned / f"{stem}.md").write_text(_record_only(tmp_path, stem), encoding="utf-8")
    loader = _loader(tmp_path, learned_dir=learned)
    common, _ = loader.knowledge_selection("ch", part=KNOWLEDGE_FIXED_COMMON)
    channel, _ = loader.knowledge_selection("ch", part=KNOWLEDGE_CHANNEL)
    assert str(learned / "_corrections.md") in common
    assert str(learned / "ch.md") not in common
    assert str(learned / "ch.md") in channel


def test_learned_document_with_only_the_skeleton_is_dropped(tmp_path: Path) -> None:
    learned = tmp_path / "learned"
    learned.mkdir()
    (learned / "_corrections.md").write_text(
        "# _corrections\n\n## 대화에서 배운 것\n\n"
        "아무봇가 대화에서 확인한 것을 날짜와 함께 쌓는다.\n"
        "틀린 것이 보이면 그 줄을 지우면 된다.\n",
        encoding="utf-8",
    )
    text = _loader(tmp_path, learned_dir=learned).knowledge_text("ch")
    assert str(learned / "_corrections.md") not in text
    assert "학습이 쌓은 지식" not in text


def test_applied_proposal_without_other_body_has_no_body(tmp_path: Path) -> None:
    learned = tmp_path / "learned"
    learned.mkdir()
    LearningApplier(learned, "아무봇").apply(
        LearningProposal(day="2026-10-22", corrections=("지난 정정",)),
    )
    text = _loader(tmp_path, learned_dir=learned).knowledge_text("ch")
    assert "틀린 것이 보이면" not in text
    assert str(learned / "_corrections.md") in text


def test_learned_document_with_body_keeps_it(tmp_path: Path) -> None:
    learned = tmp_path / "learned"
    learned.mkdir()
    (learned / "_corrections.md").write_text(
        _record_only(tmp_path, "_corrections") + "손으로 적은 규칙\n", encoding="utf-8",
    )
    text = _loader(tmp_path, learned_dir=learned).knowledge_text("ch")
    assert "손으로 적은 규칙" in text and "틀린 것이 보이면" in text
    assert "학습 기록만 있는 파일" not in text
