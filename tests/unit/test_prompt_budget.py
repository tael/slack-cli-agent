"""The whole system prompt has a byte cap; optional knowledge is dropped first when exceeded.

codex and gemini resend the full prompt on every resumed turn, so without a cap cost
grows with the knowledge files. The cap comes from docs/instruction-budget.md.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import test_prompt
from test_prompt import OWNER, base_sections, write

from slack_cli_agent.prompt.composer import SystemPromptComposer
from slack_cli_agent.prompt.knowledge import BUDGET_OMITTED_HEADER, KnowledgeLoader
from slack_cli_agent.prompt.sections import CompositionContext

# Re-export the fixture for this module. Receiving it by from-import would make
# the same-named test parameter count as a redefinition.
library = test_prompt.library
prompts_dir = test_prompt.prompts_dir


@pytest.fixture
def knowledge_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "persona" / "knowledge"
    folder.mkdir(parents=True)
    write(tmp_path / "persona" / "PERSONA.md", "페르소나 본문")
    return folder


def loader(tmp_path: Path) -> KnowledgeLoader:
    return KnowledgeLoader(tmp_path / "persona" / "PERSONA.md", tmp_path / "persona" / "knowledge")


def ctx() -> CompositionContext:
    return CompositionContext(principal=OWNER, channel_mode="private")


def assembly(tmp_path: Path, library, budget: int) -> str:
    return SystemPromptComposer(
        library, loader(tmp_path), base_sections(), budget_bytes=budget,
    ).compose(ctx())


class TestLoadedAsIsWithinBudget:
    def test_all_knowledge_is_carried(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        write(knowledge_folder / "_가.md", "가나다")
        write(knowledge_folder / "_나.md", "라마바")
        body = assembly(tmp_path, library, budget=100_000)
        assert "가나다" in body
        assert "라마바" in body
        assert BUDGET_OMITTED_HEADER not in body


class TestOptionalKnowledgeDroppedFirstWhenOverBudget:
    def test_large_file_is_dropped_entirely(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        write(knowledge_folder / "_작다.md", "짧은 지식")
        write(knowledge_folder / "_크다.md", "긴 지식 " + "가" * 4000)
        body = assembly(tmp_path, library, budget=4000)
        assert "짧은 지식" in body
        assert "가" * 4000 not in body

    def test_does_not_cut_in_middle_of_character(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        """Knowledge files are units of meaning; cutting in the middle separates
        conditions from exceptions and changes the instruction's meaning.
        """
        write(knowledge_folder / "_크다.md", "머리말 " + "가" * 4000 + " 꼬리말")
        body = assembly(tmp_path, library, budget=4000)
        assert "머리말" not in body

    def test_announces_removed_file_in_budget_header(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        write(knowledge_folder / "_크다.md", "가" * 4000)
        body = assembly(tmp_path, library, budget=4000)
        assert BUDGET_OMITTED_HEADER in body
        assert "크다" in body

    def test_distinguishes_word_mismatch_from_budget_overrun(
        self, tmp_path: Path, knowledge_folder: Path, library
    ) -> None:
        """Not loaded because it did not match and not loaded for lack of room are
        different facts; one header for both would tell the model something false.
        """
        write(knowledge_folder / "_낱말.md", "<!-- when: 없는낱말 -->\n안 맞는 지식")
        write(knowledge_folder / "_크다.md", "가" * 4000)
        body = assembly(tmp_path, library, budget=4000)
        assert "지금 싣지 않은 주제별 지식" in body
        assert BUDGET_OMITTED_HEADER in body

    def test_persona_is_not_dropped_because_of_budget(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        """Identity and safety instructions are never cut. Exceeding the cap even with
        them is a configuration error, not something to drop silently at runtime.
        """
        write(knowledge_folder / "_크다.md", "가" * 4000)
        body = assembly(tmp_path, library, budget=10)
        assert "페르소나 본문" in body


class TestBudgetAlsoAppliesToOpsAssembly:

    def test_default_budget_comes_from_config(self) -> None:
        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.prompt.composer import DEFAULT_SYSTEM_PROMPT_BUDGET_BYTES

        assert RuntimeSettings().system_prompt_budget_bytes == DEFAULT_SYSTEM_PROMPT_BUDGET_BYTES

    def test_the_assembler_receives_that_value(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        """0 or less means no cap. A way to turn it off is needed to roll back in an incident."""
        composer = SystemPromptComposer(library, loader(tmp_path), base_sections(), budget_bytes=0)
        write(knowledge_folder / "_크다.md", "가" * 4000)
        assert "가" * 4000 in composer.compose(ctx())


class TestBudgetApplicationFactLeftInRecord:
    """The model sees an omission header and the operator sees this report, so the cap can be tuned."""

    def _report(self, tmp_path: Path, library, budget: int):
        return SystemPromptComposer(
            library, loader(tmp_path), base_sections(), budget_bytes=budget,
        ).compose_with_report(ctx())

    def test_nothing_caught_means_nothing_removed(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        write(knowledge_folder / "_가.md", "가나다")
        body, report = self._report(tmp_path, library, budget=100_000)
        assert "가나다" in body
        assert report.budget_limited is False
        assert report.omitted_document_count == 0
        assert report.budget_bytes == 100_000

    def test_loaded_knowledge_body_is_returned_separately_for_review(
        self, tmp_path: Path, knowledge_folder: Path, library
    ) -> None:
        """The Stop-hook review reads this turn's knowledge; the audit record must not contain the text."""
        write(knowledge_folder / "_코드표.md", "status 4 = 배송완료")
        _, report = self._report(tmp_path, library, budget=100_000)
        assert "status 4 = 배송완료" in report.knowledge_text
        assert "페르소나 본문" not in report.knowledge_text
        assert "knowledge_text" not in report.as_audit_dict()

    def test_knowledge_dropped_by_budget_is_absent_for_review(
        self, tmp_path: Path, knowledge_folder: Path, library
    ) -> None:
        write(knowledge_folder / "_크다.md", "가" * 4000)
        report = self._report(tmp_path, library, budget=4000)[1]
        assert "가" * 4000 not in report.knowledge_text

    def test_counts_removed_count_and_bytes(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        write(knowledge_folder / "_크다.md", "가" * 4000)
        write(knowledge_folder / "_더크다.md", "나" * 4000)
        report = self._report(tmp_path, library, budget=4000)[1]
        assert report.budget_limited is True
        assert report.omitted_document_count == 2
        assert report.omitted_document_bytes == 2 * len(("가" * 4000).encode("utf-8"))

    def test_emits_size_before_and_after_trimming(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        write(knowledge_folder / "_크다.md", "가" * 4000)
        body, report = self._report(tmp_path, library, budget=4000)
        assert report.bytes_after == len(body.encode("utf-8"))
        assert report.bytes_before > report.bytes_after

    def test_before_and_after_same_if_no_upper_bound(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        write(knowledge_folder / "_크다.md", "가" * 4000)
        report = self._report(tmp_path, library, budget=0)[1]
        assert report.budget_bytes is None
        assert report.bytes_before == report.bytes_after
        assert report.budget_limited is False


class TestBudgetBoundaryAndUnit:

    def _body(self, tmp_path: Path, library, budget: int, learned: Path | None = None) -> str:
        loader = KnowledgeLoader(
            tmp_path / "persona" / "PERSONA.md", tmp_path / "persona" / "knowledge",
            learned_dir=learned,
        )
        return SystemPromptComposer(
            library, loader, base_sections(), budget_bytes=budget,
        ).compose(ctx())

    def test_measures_in_bytes_not_characters(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        """A Hangul character is 3 bytes; measuring in characters would load three times as much."""
        write(knowledge_folder / "_한글.md", "가" * 500)
        combination = SystemPromptComposer(
            library, loader(tmp_path), base_sections(), budget_bytes=100_000,
        )
        pinned = len(combination.compose(ctx()).encode("utf-8")) - 1500
        chunk = "가" * 100  # The notice text also contains this character, so compare a chunk.
        assert chunk not in self._body(tmp_path, library, budget=pinned + 1499)
        assert chunk in self._body(tmp_path, library, budget=pinned + 1600)

    def test_an_exact_fit_is_loaded(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        write(knowledge_folder / "_가.md", "가나다")
        whole = len(self._body(tmp_path, library, budget=100_000).encode("utf-8"))
        assert "가나다" in self._body(tmp_path, library, budget=whole)
        assert "가나다" not in self._body(tmp_path, library, budget=whole - 1)

    def test_skips_large_one_and_loads_later_small_one(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        """File order is alphabetical, not priority. One big early file must not make
        everything after it be dropped.
        """
        write(knowledge_folder / "_1큰것.md", "가" * 4000)
        write(knowledge_folder / "_2작은것.md", "살아남는 지식")
        body = self._body(tmp_path, library, budget=4000)
        assert "살아남는 지식" in body
        assert "가" * 4000 not in body

    def test_learning_knowledge_is_extracted_per_file(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        """Merged into one, it would drop as a whole and the omission notice would name only the first file."""
        learned = tmp_path / "learned"
        learned.mkdir()
        write(learned / "_큰학습.md", "가" * 4000)
        write(learned / "_작은학습.md", "남는 학습")
        body = self._body(tmp_path, library, budget=4000, learned=learned)
        assert "남는 학습" in body
        assert "큰학습" in body

    def test_result_does_not_exceed_budget(self, tmp_path: Path, knowledge_folder: Path, library) -> None:
        """The cap only holds if the omission notice and header are counted too."""
        for i in range(6):
            write(knowledge_folder / f"_{i}.md", "가" * 900)
        combination = SystemPromptComposer(
            library, loader(tmp_path), base_sections(), budget_bytes=100_000,
        )
        pinned = len(combination.compose(ctx()).encode("utf-8")) - 6 * 2700
        budget = pinned + 5000
        assert len(self._body(tmp_path, library, budget=budget).encode("utf-8")) <= budget
