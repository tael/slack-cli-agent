"""Learning proposal value object and store.

A missing file and unparseable JSON are distinct Outcomes; collapsing both into
None would read as "no proposal".
"""

from __future__ import annotations

import json
from pathlib import Path

from slack_cli_agent.core.result import OutcomeKind
from slack_cli_agent.learning.proposal import LearningProposal, ProposalStore


def make_data(**overrides):
    data = {
        "writing_style": ["문장을 짧게 써라"],
        "channel_knowledge": {"공지": ["9월 회의는 매주 화요일이다"]},
        "corrections": ["재고 조회는 /stock 이다"],
        "note": "",
    }
    data.update(overrides)
    return data


class TestLearningProposal:
    def test_from_dict_moves_fields_as_is(self) -> None:
        proposal = LearningProposal.from_dict("2026-09-14", make_data())
        assert proposal.day == "2026-09-14"
        assert proposal.writing_style == ("문장을 짧게 써라",)
        assert proposal.channel_knowledge == {"공지": ("9월 회의는 매주 화요일이다",)}
        assert proposal.corrections == ("재고 조회는 /stock 이다",)

    def test_missing_key_is_filled_with_blank_value(self) -> None:
        proposal = LearningProposal.from_dict("2026-09-14", {})
        assert proposal.writing_style == ()
        assert proposal.channel_knowledge == {}
        assert proposal.corrections == ()
        assert proposal.note == ""

    def test_has_content_is_false_when_nothing_is_there(self) -> None:
        empty = LearningProposal.from_dict("2026-09-14", {})
        assert empty.has_content is False

    def test_has_content_is_true_with_only_channel_knowledge(self) -> None:
        proposal = LearningProposal.from_dict(
            "2026-09-14", {"channel_knowledge": {"공지": ["사실 하나"]}}
        )
        assert proposal.has_content is True

    def test_to_dict_is_the_inverse_of_from_dict(self) -> None:
        data = make_data()
        proposal = LearningProposal.from_dict("2026-09-14", data)
        assert proposal.to_dict() == data


class TestProposalStore:
    def test_a_missing_directory_means_absence(self, tmp_path: Path) -> None:
        store = ProposalStore(tmp_path / "proposals")
        outcome = store.latest()
        assert outcome.kind is OutcomeKind.ABSENT

    def test_missing_file_is_absence(self, tmp_path: Path) -> None:
        tmp_path.mkdir(exist_ok=True)
        store = ProposalStore(tmp_path)
        outcome = store.latest()
        assert outcome.kind is OutcomeKind.ABSENT

    def test_reads_the_file_with_the_latest_date(self, tmp_path: Path) -> None:
        (tmp_path / "2026-09-10.json").write_text(
            json.dumps(make_data(note="옛날 것")), encoding="utf-8"
        )
        (tmp_path / "2026-09-14.json").write_text(
            json.dumps(make_data(note="최근 것")), encoding="utf-8"
        )
        store = ProposalStore(tmp_path)
        outcome = store.latest()
        assert outcome.is_found
        proposal = outcome.value()
        assert proposal.day == "2026-09-14"
        assert proposal.note == "최근 것"

    def test_broken_json_is_unjudgeable(self, tmp_path: Path) -> None:
        (tmp_path / "2026-09-14.json").write_text("{이건 json이 아니다", encoding="utf-8")
        store = ProposalStore(tmp_path)
        outcome = store.latest()
        assert outcome.kind is OutcomeKind.UNKNOWN

    def test_save_writes_atomically_to_the_day_json_file(self, tmp_path: Path) -> None:
        store = ProposalStore(tmp_path)
        proposal = LearningProposal.from_dict("2026-09-14", make_data())
        path = store.save(proposal)
        assert path == tmp_path / "2026-09-14.json"
        assert json.loads(path.read_text(encoding="utf-8")) == make_data()
        assert sorted(p.name for p in tmp_path.iterdir()) == ["2026-09-14.json"]

    def test_after_save_it_is_read_as_is_via_latest(self, tmp_path: Path) -> None:
        store = ProposalStore(tmp_path)
        store.save(LearningProposal.from_dict("2026-09-14", make_data()))
        outcome = store.latest()
        assert outcome.is_found
        assert outcome.value().day == "2026-09-14"

    def test_mark_applied_leaves_an_applied_file(self, tmp_path: Path) -> None:
        store = ProposalStore(tmp_path)
        store.mark_applied("2026-09-14", {"공지": 2})
        applied = json.loads((tmp_path / "2026-09-14.applied").read_text(encoding="utf-8"))
        assert applied["done"] == {"공지": 2}
        assert "applied_at" in applied


class TestProposalLookupOnlyReadsDatedFiles:
    """Another JSON file in the same directory must not be read as a proposal by
    latest().
    """

    def test_a_name_that_is_not_a_date_is_not_a_proposal(self, tmp_path: Path) -> None:
        store = ProposalStore(tmp_path)
        store.save(LearningProposal(day="2026-09-14", corrections=("고침",)))
        (tmp_path / "2026-09-14.progress.json").write_text("{}", encoding="utf-8")

        proposal = store.latest().value()
        assert proposal.day == "2026-09-14"
        assert proposal.corrections == ("고침",)

    def test_with_no_proposals_at_all_the_result_is_absence(self, tmp_path: Path) -> None:
        (tmp_path / "메모.json").write_text("{}", encoding="utf-8")
        assert ProposalStore(tmp_path).latest().is_absent
