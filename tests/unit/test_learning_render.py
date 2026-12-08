"""Learning proposal rendering.

The management-command reply carries a title and an apply notice. The batch
summary DM has no title and adds a note when nothing was extracted.
"""

from __future__ import annotations

from typing import Any

from slack_cli_agent.learning.progress import ChannelFailure, FailureKind
from slack_cli_agent.learning.proposal import LearningProposal
from slack_cli_agent.learning.render import ProposalRenderer


def make_proposal(**overrides) -> LearningProposal:
    base: dict[str, Any] = {
        "day": "2026-09-14",
        "writing_style": ("문장을 짧게 써라",),
        "channel_knowledge": {"공지": ("9월 회의는 매주 화요일이다",)},
        "corrections": ("재고 조회는 /stock 이다",),
        "note": "",
    }
    base.update(overrides)
    return LearningProposal(**base)


class TestRenderForDisplay:
    def test_the_title_and_the_application_guidance_are_attached(self) -> None:
        text = ProposalRenderer().render_for_display(make_proposal())
        assert text.startswith("*2026-09-14 학습 제안*")
        assert "반영하시려면 `학습 반영` 이라고 해주세요." in text

    def test_form_correction_and_corrected_ones_come_before_channel_knowledge(self) -> None:
        text = ProposalRenderer().render_for_display(make_proposal())
        style_idx = text.index("*형식 교정*")
        corr_idx = text.index("*정정된 것*")
        channel_idx = text.index("*공지 확정 사실*")
        assert style_idx < corr_idx < channel_idx

    def test_items_come_out_as_bullets(self) -> None:
        text = ProposalRenderer().render_for_display(make_proposal())
        assert "- 문장을 짧게 써라" in text
        assert "- 9월 회의는 매주 화요일이다" in text
        assert "- 재고 조회는 /stock 이다" in text

    def test_empty_item_is_omitted(self) -> None:
        empty = make_proposal(writing_style=(), corrections=(), channel_knowledge={})
        text = ProposalRenderer().render_for_display(empty)
        assert "*형식 교정*" not in text
        assert "*정정된 것*" not in text


class TestRenderSummary:
    def test_only_items_appear_without_a_title(self) -> None:
        text = ProposalRenderer().render_summary(make_proposal())
        assert "학습 제안" not in text
        assert "*형식 교정*" in text
        assert "*공지 확정 사실*" in text
        assert "*정정된 것*" in text

    def test_order_is_form_correction_channel_knowledge_then_corrected_ones(self) -> None:
        text = ProposalRenderer().render_summary(make_proposal())
        style_idx = text.index("*형식 교정*")
        channel_idx = text.index("*공지 확정 사실*")
        corr_idx = text.index("*정정된 것*")
        assert style_idx < channel_idx < corr_idx

    def test_nothing_present_appends_guidance_phrase_and_note(self) -> None:
        empty = make_proposal(
            writing_style=(), corrections=(), channel_knowledge={},
            note="오늘은 반응이 없었다",
        )
        text = ProposalRenderer().render_summary(empty)
        assert text == "오늘은 새로 배울 게 없었어요.\n오늘은 반응이 없었다"

    def test_nothing_and_no_note_gives_only_the_guidance_phrase(self) -> None:
        empty = make_proposal(writing_style=(), corrections=(), channel_knowledge={}, note="")
        text = ProposalRenderer().render_summary(empty)
        assert text == "오늘은 새로 배울 게 없었어요."


class TestBatchSummaryAlsoIncludesFailures:
    def _failure(self, channel: str, kind: FailureKind) -> ChannelFailure:
        return ChannelFailure(channel=channel, kind=kind, detail="사유")

    def test_failure_section_also_appears_even_with_items(self) -> None:
        text = ProposalRenderer().render_batch_summary(
            make_proposal(), (self._failure("잡담", FailureKind.ENGINE_FAILED),))
        assert "*형식 교정*" in text
        assert "잡담" in text

    def test_limit_exhaustion_reveals_that_approval_releases_it(self) -> None:
        text = ProposalRenderer().render_batch_summary(
            make_proposal(), (self._failure("잡담", FailureKind.USAGE_LIMIT),))
        assert "승인" in text

    def test_reason_code_name_is_not_shown_as_is(self) -> None:
        text = ProposalRenderer().render_batch_summary(
            make_proposal(), (self._failure("잡담", FailureKind.ENGINE_FAILED),))
        assert "engine_failed" not in text

    def test_same_as_summary_when_no_failure(self) -> None:
        proposal = make_proposal()
        assert ProposalRenderer().render_batch_summary(proposal, ()) == \
            ProposalRenderer().render_summary(proposal)

    def test_failure_is_visible_even_if_nothing_extracted(self) -> None:
        empty = make_proposal(writing_style=(), corrections=(), channel_knowledge={}, note="")
        text = ProposalRenderer().render_batch_summary(
            empty, (self._failure("잡담", FailureKind.ENGINE_FAILED),))
        assert "잡담" in text
