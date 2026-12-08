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
def 지식폴더(tmp_path: Path) -> Path:
    폴더 = tmp_path / "persona" / "knowledge"
    폴더.mkdir(parents=True)
    write(tmp_path / "persona" / "PERSONA.md", "페르소나 본문")
    return 폴더


def 로더(tmp_path: Path) -> KnowledgeLoader:
    return KnowledgeLoader(tmp_path / "persona" / "PERSONA.md", tmp_path / "persona" / "knowledge")


def ctx() -> CompositionContext:
    return CompositionContext(principal=OWNER, channel_mode="private")


def 조립(tmp_path: Path, library, 예산: int) -> str:
    return SystemPromptComposer(
        library, 로더(tmp_path), base_sections(), budget_bytes=예산,
    ).compose(ctx())


class Test예산_안이면_그대로_싣는다:
    def test_지식이_전부_실린다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        write(지식폴더 / "_가.md", "가나다")
        write(지식폴더 / "_나.md", "라마바")
        본문 = 조립(tmp_path, library, 예산=100_000)
        assert "가나다" in 본문
        assert "라마바" in 본문
        assert BUDGET_OMITTED_HEADER not in 본문


class Test예산을_넘으면_선택_지식부터_뺀다:
    def test_큰_파일이_통째로_빠진다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        write(지식폴더 / "_작다.md", "짧은 지식")
        write(지식폴더 / "_크다.md", "긴 지식 " + "가" * 4000)
        본문 = 조립(tmp_path, library, 예산=4000)
        assert "짧은 지식" in 본문
        assert "가" * 4000 not in 본문

    def test_문자_중간에서_자르지_않는다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        """Knowledge files are units of meaning; cutting in the middle separates
        conditions from exceptions and changes the instruction's meaning.
        """
        write(지식폴더 / "_크다.md", "머리말 " + "가" * 4000 + " 꼬리말")
        본문 = 조립(tmp_path, library, 예산=4000)
        assert "머리말" not in 본문

    def test_뺀_파일을_예산_헤더로_알린다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        write(지식폴더 / "_크다.md", "가" * 4000)
        본문 = 조립(tmp_path, library, 예산=4000)
        assert BUDGET_OMITTED_HEADER in 본문
        assert "크다" in 본문

    def test_낱말_불일치와_예산_초과를_가른다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        """Not loaded because it did not match and not loaded for lack of room are
        different facts; one header for both would tell the model something false.
        """
        write(지식폴더 / "_낱말.md", "<!-- when: 없는낱말 -->\n안 맞는 지식")
        write(지식폴더 / "_크다.md", "가" * 4000)
        본문 = 조립(tmp_path, library, 예산=4000)
        assert "지금 싣지 않은 주제별 지식" in 본문
        assert BUDGET_OMITTED_HEADER in 본문

    def test_페르소나는_예산_때문에_빠지지_않는다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        """Identity and safety instructions are never cut. Exceeding the cap even with
        them is a configuration error, not something to drop silently at runtime.
        """
        write(지식폴더 / "_크다.md", "가" * 4000)
        본문 = 조립(tmp_path, library, 예산=10)
        assert "페르소나 본문" in 본문


class Test운영_조립에도_예산이_걸린다:

    def test_기본_예산이_설정에서_온다(self) -> None:
        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.prompt.composer import DEFAULT_SYSTEM_PROMPT_BUDGET_BYTES

        assert RuntimeSettings().system_prompt_budget_bytes == DEFAULT_SYSTEM_PROMPT_BUDGET_BYTES

    def test_조립기가_그_값을_받는다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        """0 or less means no cap. A way to turn it off is needed to roll back in an incident."""
        composer = SystemPromptComposer(library, 로더(tmp_path), base_sections(), budget_bytes=0)
        write(지식폴더 / "_크다.md", "가" * 4000)
        assert "가" * 4000 in composer.compose(ctx())


class Test예산이_걸린_사실이_기록에_남는다:
    """The model sees an omission header and the operator sees this report, so the cap can be tuned."""

    def _보고(self, tmp_path: Path, library, 예산: int):
        return SystemPromptComposer(
            library, 로더(tmp_path), base_sections(), budget_bytes=예산,
        ).compose_with_report(ctx())

    def test_안_걸리면_뺀_것이_없다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        write(지식폴더 / "_가.md", "가나다")
        본문, 보고 = self._보고(tmp_path, library, 예산=100_000)
        assert "가나다" in 본문
        assert 보고.budget_limited is False
        assert 보고.omitted_document_count == 0
        assert 보고.budget_bytes == 100_000

    def test_실린_지식_본문을_검수용으로_따로_돌려준다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        """The Stop-hook review reads this turn's knowledge; the audit record must not contain the text."""
        write(지식폴더 / "_코드표.md", "status 4 = 배송완료")
        _, 보고 = self._보고(tmp_path, library, 예산=100_000)
        assert "status 4 = 배송완료" in 보고.knowledge_text
        assert "페르소나 본문" not in 보고.knowledge_text
        assert "knowledge_text" not in 보고.as_audit_dict()

    def test_예산에_걸려_빠진_지식은_검수용에도_없다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        write(지식폴더 / "_크다.md", "가" * 4000)
        보고 = self._보고(tmp_path, library, 예산=4000)[1]
        assert "가" * 4000 not in 보고.knowledge_text

    def test_뺀_건수와_바이트를_센다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        write(지식폴더 / "_크다.md", "가" * 4000)
        write(지식폴더 / "_더크다.md", "나" * 4000)
        보고 = self._보고(tmp_path, library, 예산=4000)[1]
        assert 보고.budget_limited is True
        assert 보고.omitted_document_count == 2
        assert 보고.omitted_document_bytes == 2 * len(("가" * 4000).encode("utf-8"))

    def test_자르기_전후_크기를_함께_낸다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        write(지식폴더 / "_크다.md", "가" * 4000)
        본문, 보고 = self._보고(tmp_path, library, 예산=4000)
        assert 보고.bytes_after == len(본문.encode("utf-8"))
        assert 보고.bytes_before > 보고.bytes_after

    def test_상한이_없으면_전후가_같다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        write(지식폴더 / "_크다.md", "가" * 4000)
        보고 = self._보고(tmp_path, library, 예산=0)[1]
        assert 보고.budget_bytes is None
        assert 보고.bytes_before == 보고.bytes_after
        assert 보고.budget_limited is False


class Test예산_경계와_단위:

    def _본문(self, tmp_path: Path, library, 예산: int, learned: Path | None = None) -> str:
        loader = KnowledgeLoader(
            tmp_path / "persona" / "PERSONA.md", tmp_path / "persona" / "knowledge",
            learned_dir=learned,
        )
        return SystemPromptComposer(
            library, loader, base_sections(), budget_bytes=예산,
        ).compose(ctx())

    def test_글자_수가_아니라_바이트로_잰다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        """A Hangul character is 3 bytes; measuring in characters would load three times as much."""
        write(지식폴더 / "_한글.md", "가" * 500)
        조합 = SystemPromptComposer(
            library, 로더(tmp_path), base_sections(), budget_bytes=100_000,
        )
        고정 = len(조합.compose(ctx()).encode("utf-8")) - 1500
        덩어리 = "가" * 100  # The notice text also contains this character, so compare a chunk.
        assert 덩어리 not in self._본문(tmp_path, library, 예산=고정 + 1499)
        assert 덩어리 in self._본문(tmp_path, library, 예산=고정 + 1600)

    def test_딱_맞으면_싣는다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        write(지식폴더 / "_가.md", "가나다")
        전체 = len(self._본문(tmp_path, library, 예산=100_000).encode("utf-8"))
        assert "가나다" in self._본문(tmp_path, library, 예산=전체)
        assert "가나다" not in self._본문(tmp_path, library, 예산=전체 - 1)

    def test_큰_것을_건너뛰고_뒤의_작은_것을_싣는다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        """File order is alphabetical, not priority. One big early file must not make
        everything after it be dropped.
        """
        write(지식폴더 / "_1큰것.md", "가" * 4000)
        write(지식폴더 / "_2작은것.md", "살아남는 지식")
        본문 = self._본문(tmp_path, library, 예산=4000)
        assert "살아남는 지식" in 본문
        assert "가" * 4000 not in 본문

    def test_학습_지식도_파일_단위로_뺀다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        """Merged into one, it would drop as a whole and the omission notice would name only the first file."""
        learned = tmp_path / "learned"
        learned.mkdir()
        write(learned / "_큰학습.md", "가" * 4000)
        write(learned / "_작은학습.md", "남는 학습")
        본문 = self._본문(tmp_path, library, 예산=4000, learned=learned)
        assert "남는 학습" in 본문
        assert "큰학습" in 본문

    def test_결과가_예산을_넘지_않는다(self, tmp_path: Path, 지식폴더: Path, library) -> None:
        """The cap only holds if the omission notice and header are counted too."""
        for i in range(6):
            write(지식폴더 / f"_{i}.md", "가" * 900)
        조합 = SystemPromptComposer(
            library, 로더(tmp_path), base_sections(), budget_bytes=100_000,
        )
        고정 = len(조합.compose(ctx()).encode("utf-8")) - 6 * 2700
        예산 = 고정 + 5000
        assert len(self._본문(tmp_path, library, 예산=예산).encode("utf-8")) <= 예산
