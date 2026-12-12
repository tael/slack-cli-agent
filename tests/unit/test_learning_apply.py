"""Applying and reverting learning proposals in knowledge files.

Each line gets a `<!-- learn:YYYY-MM-DD -->` tag, and revert removes only tagged
lines. Sentences already in the file are not added twice.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from slack_cli_agent.learning.apply import LearningApplier, LearningReverter
from slack_cli_agent.learning.proposal import LearningProposal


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


class TestLearningApplier:
    def test_channel_knowledge_accumulates_in_the_channel_file(self, tmp_path: Path) -> None:
        applier = LearningApplier(tmp_path, bot_name="봇")
        done = applier.apply(make_proposal())
        text = (tmp_path / "공지.md").read_text(encoding="utf-8")
        assert "9월 회의는 매주 화요일이다" in text
        assert "<!-- learn:2026-09-14 -->" in text
        assert done["공지"] == 1

    def test_form_correction_accumulates_in_the_underscore_writing_style_file(self, tmp_path: Path) -> None:
        applier = LearningApplier(tmp_path, bot_name="봇")
        done = applier.apply(make_proposal())
        text = (tmp_path / "_writing-style.md").read_text(encoding="utf-8")
        assert "문장을 짧게 써라" in text
        assert done["_writing-style"] == 1

    def test_corrected_ones_accumulate_in_the_underscore_corrections_file(self, tmp_path: Path) -> None:
        applier = LearningApplier(tmp_path, bot_name="봇")
        done = applier.apply(make_proposal())
        text = (tmp_path / "_corrections.md").read_text(encoding="utf-8")
        assert "재고 조회는 /stock 이다" in text
        assert done["_corrections"] == 1

    def test_same_sentence_is_not_included_twice(self, tmp_path: Path) -> None:
        applier = LearningApplier(tmp_path, bot_name="봇")
        applier.apply(make_proposal())
        done = applier.apply(make_proposal(day="2026-09-15"))
        assert done == {}
        text = (tmp_path / "공지.md").read_text(encoding="utf-8")
        assert text.count("9월 회의는 매주 화요일이다") == 1

    def test_empty_proposal_writes_nothing(self, tmp_path: Path) -> None:
        applier = LearningApplier(tmp_path, bot_name="봇")
        empty = LearningProposal(day="2026-09-14")
        done = applier.apply(empty)
        assert done == {}
        assert not list(tmp_path.glob("*.md"))

    def test_write_replaces_via_a_temp_file(self, tmp_path: Path) -> None:
        applier = LearningApplier(tmp_path, bot_name="봇")
        applier.apply(make_proposal())
        assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


class TestLearningReverter:
    def test_erases_only_lines_tagged_for_that_day(self, tmp_path: Path) -> None:
        applier = LearningApplier(tmp_path, bot_name="봇")
        applier.apply(make_proposal(day="2026-09-14"))
        applier.apply(make_proposal(
            day="2026-09-15",
            writing_style=(), corrections=(),
            channel_knowledge={"공지": ("10월엔 회의가 없다",)},
        ))
        reverter = LearningReverter(tmp_path)
        removed = reverter.revert("2026-09-14")
        assert removed > 0
        text = (tmp_path / "공지.md").read_text(encoding="utf-8")
        assert "9월 회의는 매주 화요일이다" not in text
        assert "10월엔 회의가 없다" in text

    def test_if_nothing_was_applied_it_returns_0(self, tmp_path: Path) -> None:
        tmp_path.mkdir(exist_ok=True)
        reverter = LearningReverter(tmp_path)
        assert reverter.revert("2026-09-14") == 0

    def test_a_missing_knowledge_directory_gives_0_without_an_exception(self, tmp_path: Path) -> None:
        reverter = LearningReverter(tmp_path / "없는곳")
        assert reverter.revert("2026-09-14") == 0
