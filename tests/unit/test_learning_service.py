"""LearningService — single entry point for admin commands.

Show, apply and revert each return the message string to send to a person.
"""

from __future__ import annotations

from pathlib import Path

from slack_cli_agent.learning.apply import LearningApplier, LearningReverter
from slack_cli_agent.learning.proposal import LearningProposal, ProposalStore
from slack_cli_agent.learning.render import ProposalRenderer
from slack_cli_agent.learning.service import LearningService


def make_service(tmp_path: Path) -> LearningService:
    proposals = ProposalStore(tmp_path / "proposals")
    knowledge = tmp_path / "knowledge"
    return LearningService(
        store=proposals,
        applier=LearningApplier(knowledge, bot_name="봇"),
        reverter=LearningReverter(knowledge),
        renderer=ProposalRenderer(),
    )


def save_default_proposal(tmp_path: Path, day: str = "2026-09-14") -> None:
    ProposalStore(tmp_path / "proposals").save(
        LearningProposal(
            day=day,
            writing_style=("문장을 짧게 써라",),
            channel_knowledge={"공지": ("9월 회의는 매주 화요일이다",)},
            corrections=(),
        )
    )


class TestShowProposal:
    def test_without_a_proposal_guidance_is_given(self, tmp_path: Path) -> None:
        service = make_service(tmp_path)
        assert service.show_proposal() == "아직 학습 제안이 없어요."

    def test_with_a_proposal_it_is_rendered(self, tmp_path: Path) -> None:
        save_default_proposal(tmp_path)
        service = make_service(tmp_path)
        text = service.show_proposal()
        assert "9월 회의는 매주 화요일이다" in text
        assert "학습 반영" in text

    def test_a_broken_proposal_file_is_reported_as_unreadable(self, tmp_path: Path) -> None:
        proposals_dir = tmp_path / "proposals"
        proposals_dir.mkdir(parents=True)
        (proposals_dir / "2026-09-14.json").write_text("{깨짐", encoding="utf-8")
        service = make_service(tmp_path)
        text = service.show_proposal()
        assert "읽지 못했" in text


class TestApplyLatest:
    def test_without_a_proposal_guidance_is_given(self, tmp_path: Path) -> None:
        service = make_service(tmp_path)
        assert service.apply_latest() == "반영할 학습 제안이 없어요."

    def test_applying_carries_the_apply_result_and_the_undo_guidance(self, tmp_path: Path) -> None:
        save_default_proposal(tmp_path)
        service = make_service(tmp_path)
        text = service.apply_latest()
        assert "2026-09-14 에 배운 걸 반영했어요." in text
        assert "공지 1건" in text
        assert "학습 되돌리기 2026-09-14" in text

    def test_applying_twice_says_there_is_nothing_new_to_apply(self, tmp_path: Path) -> None:
        save_default_proposal(tmp_path)
        service = make_service(tmp_path)
        service.apply_latest()
        text = service.apply_latest()
        assert "새로 반영할 내용이 없어요" in text

    def test_applying_leaves_an_applied_record(self, tmp_path: Path) -> None:
        save_default_proposal(tmp_path)
        service = make_service(tmp_path)
        service.apply_latest()
        assert (tmp_path / "proposals" / "2026-09-14.applied").exists()


class TestRevert:
    def test_gives_guidance_if_not_a_date_form(self, tmp_path: Path) -> None:
        service = make_service(tmp_path)
        assert "예 : 학습 되돌리기" in service.revert("아무거나")

    def test_if_nothing_was_applied_it_gives_guidance(self, tmp_path: Path) -> None:
        service = make_service(tmp_path)
        assert service.revert("2026-09-14") == "2026-09-14 에 반영된 게 없어요."

    def test_after_applying_and_undoing_it_reports_the_number_of_erased_lines(self, tmp_path: Path) -> None:
        save_default_proposal(tmp_path)
        service = make_service(tmp_path)
        service.apply_latest()
        text = service.revert("2026-09-14")
        assert "2026-09-14 에 반영한" in text
        assert "줄을 지웠어요." in text
