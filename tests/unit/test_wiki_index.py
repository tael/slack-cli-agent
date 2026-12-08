"""The wiki index loads every turn regardless of when: triggers; the model opens body pages itself."""

from __future__ import annotations

from pathlib import Path

import pytest

from slack_cli_agent.config.paths import StatePaths
from slack_cli_agent.prompt.knowledge import WIKI_INDEX_MIRROR, KnowledgeLoader

INDEX = (
    "<!-- 매 턴 실린다 -->\n# 위키 목차\n\n"
    "주제가 맞으면 {wiki}/<이름>.md 를 Read 로 연다.\n\n"
    "- 월정산-원천 : 월정산이 읽는 원천\n"
)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def dirs(tmp_path: Path) -> tuple[Path, Path]:
    knowledge = tmp_path / "persona" / "knowledge"
    wiki = tmp_path / "persona" / "wiki"
    knowledge.mkdir(parents=True)
    wiki.mkdir(parents=True)
    return knowledge, wiki


def loader(knowledge: Path, wiki: Path | None) -> KnowledgeLoader:
    return KnowledgeLoader(knowledge.parent / "PERSONA.md", knowledge, wiki_dir=wiki)


class TestWikiTableOfContentsLoaded:
    def test_loads_regardless_of_request_words(self, dirs: tuple[Path, Path]) -> None:
        knowledge, wiki = dirs
        write(wiki / "index.md", INDEX.format(wiki=wiki))
        text = loader(knowledge, wiki).knowledge_text("", prompt="아무 말")
        assert "# 위키 목차" in text
        assert "월정산-원천" in text

    def test_body_page_is_not_included(self, dirs: tuple[Path, Path]) -> None:
        knowledge, wiki = dirs
        write(wiki / "index.md", INDEX.format(wiki=wiki))
        write(wiki / "월정산-원천.md", "본문 내용")
        assert "본문 내용" not in loader(knowledge, wiki).knowledge_text("")

    def test_it_expands_a_tilde_path_to_an_absolute_path(
        self, dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Read only accepts absolute paths; a leftover ~ leaves the page unopenable."""
        knowledge, wiki = dirs
        home = wiki.parent.parent
        monkeypatch.setenv("HOME", str(home))
        rel = wiki.relative_to(home)
        write(wiki / "index.md", INDEX.format(wiki=f"~/{rel}"))
        text = loader(knowledge, wiki).knowledge_text("")
        assert f"{wiki}/<이름>.md" in text
        assert "~/" not in text

    def test_a_copy_made_by_the_mirror_is_not_loaded_twice(self, dirs: tuple[Path, Path]) -> None:
        knowledge, wiki = dirs
        write(wiki / "index.md", INDEX.format(wiki=wiki))
        write(knowledge / WIKI_INDEX_MIRROR, INDEX.format(wiki=wiki))
        text = loader(knowledge, wiki).knowledge_text("")
        assert text.count("# 위키 목차") == 1

    def test_without_a_table_of_contents_the_mirror_copy_is_loaded_as_is(self, dirs: tuple[Path, Path]) -> None:
        knowledge, wiki = dirs
        write(knowledge / WIKI_INDEX_MIRROR, INDEX.format(wiki=wiki))
        assert loader(knowledge, wiki).knowledge_text("").count("# 위키 목차") == 1

    def test_behaves_as_before_without_wiki_directory(self, dirs: tuple[Path, Path]) -> None:
        knowledge, wiki = dirs
        write(wiki / "index.md", INDEX.format(wiki=wiki))
        write(knowledge / "_공통.md", "공통 지식")
        text = loader(knowledge, None).knowledge_text("")
        assert "공통 지식" in text
        assert "# 위키 목차" not in text

    def test_comes_after_common_knowledge_and_before_channel_knowledge(self, dirs: tuple[Path, Path]) -> None:
        """Channel knowledge must come after the index so the channel side wins."""
        knowledge, wiki = dirs
        write(wiki / "index.md", INDEX.format(wiki=wiki))
        write(knowledge / "_공통.md", "공통 지식")
        write(knowledge / "잡담.md", "채널 지식")
        text = loader(knowledge, wiki).knowledge_text("잡담")
        assert text.index("공통 지식") < text.index("# 위키 목차") < text.index("채널 지식")


def test_bot_path_has_wiki_directory(tmp_path: Path) -> None:
    paths = StatePaths(tmp_path)
    assert paths.wiki == paths.persona / "wiki"
