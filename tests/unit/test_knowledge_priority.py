"""Budget judging goes by priority; rendering keeps input order."""

from __future__ import annotations

from pathlib import Path

from slack_cli_agent.prompt.knowledge import KnowledgeLoader


def _loader(tmp_path: Path, files: dict[str, str]) -> KnowledgeLoader:
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    for name, text in files.items():
        (knowledge / name).write_text(text, encoding="utf-8")
    return KnowledgeLoader(tmp_path / "PERSONA.md", knowledge)


def test_channel_document_beats_large_fixed_document(tmp_path: Path) -> None:
    loader = _loader(tmp_path, {"_big.md": "큰" * 1000, "general.md": "채널 원문"})
    text, omitted = loader.knowledge_selection("general", "", budget=800)
    assert "채널 원문" in text
    assert [d.path.name for d in omitted] == ["_big.md"]


def test_priority_mark_beats_unmarked_document_of_same_size(tmp_path: Path) -> None:
    body = "가" * 300
    loader = _loader(tmp_path, {
        "_a.md": "# a\n" + body,
        "_b.md": "<!-- priority: high -->\n# b\n" + body[:-4],
    })
    text, omitted = loader.knowledge_selection("", "", budget=1500)
    assert "# b" in text
    assert [d.path.name for d in omitted] == ["_a.md"]


def test_kept_order_follows_input_order(tmp_path: Path) -> None:
    loader = _loader(tmp_path, {
        "_a.md": "AAA",
        "_b.md": "<!-- priority: high -->\nBBB",
        "general.md": "CCC",
    })
    text, omitted = loader.knowledge_selection("general", "")
    assert not omitted
    assert text.index("AAA") < text.index("BBB") < text.index("CCC")
    text, _ = loader.knowledge_selection("general", "", budget=10_000)
    assert text.index("AAA") < text.index("BBB") < text.index("CCC")


def test_when_and_priority_marks_in_either_order(tmp_path: Path) -> None:
    loader = _loader(tmp_path, {
        "_x.md": "<!-- when: 엑스 -->\n<!-- priority: high -->\nXXX",
        "_y.md": "<!-- priority: high -->\n<!-- when: 와이 -->\nYYY",
    })
    assert KnowledgeLoader._triggers("<!-- when: 엑스 -->\n<!-- priority: high -->\nX") == ["엑스"]
    text, skipped = loader.documents("", "엑스")
    assert [d.path.name for d in text] == ["_x.md"]
    assert [p.name for p in skipped] == ["_y.md"]
    text, skipped = loader.documents("", "와이")
    assert [d.path.name for d in text] == ["_y.md"]
    assert "<!-- priority: high -->" in text[0].text
