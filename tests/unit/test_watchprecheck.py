"""Pre-check for merge-only PR watches: extraction, strictness, and no engine call."""

from __future__ import annotations

import json
from collections.abc import Sequence

import pytest
from test_watchrunner import clocked_queue, config, fake_audit, fake_channel_list, fake_publish, response

from slack_cli_agent.observability.audit import WATCH_CHECKED_KIND, WATCH_FINISHED_KIND
from slack_cli_agent.reliability.watchprecheck import (
    GhPrPrecheck,
    GhResult,
    PrState,
    extract_pr_target,
    is_merge_only,
)
from slack_cli_agent.reliability.watchrunner import WatchJobChecker
from slack_cli_agent.storage.database import Database

URL = "https://github.com/acme/widgets/pull/12"


class fake_gh:
    def __init__(self, state: str = "OPEN", merged_at: str | None = None, returncode: int = 0,
                 stdout: str | None = None) -> None:
        payload = stdout if stdout is not None else json.dumps({"state": state, "mergedAt": merged_at})
        self._result = GhResult(returncode=returncode, stdout=payload)
        self.calls: list[Sequence[str]] = []

    def __call__(self, args: Sequence[str], timeout: float) -> GhResult:
        self.calls.append(list(args))
        return self._result


class TestExtraction:
    def test_full_url(self) -> None:
        target = extract_pr_target(f"{URL} 머지되면")
        assert target is not None and target.repo == "acme/widgets" and target.number == 12

    def test_explicit_repo_and_number(self) -> None:
        target = extract_pr_target("acme/widgets#7 머지 확인")
        assert target is not None and target.number == 7

    def test_bare_number_is_not_a_target(self) -> None:
        assert extract_pr_target("PR #7 머지되면") is None

    def test_two_different_prs_are_ambiguous(self) -> None:
        assert extract_pr_target(f"{URL} 와 acme/widgets#13 머지") is None

    def test_same_pr_written_twice_is_one_target(self) -> None:
        assert extract_pr_target(f"{URL} 머지 acme/widgets#12") is not None


class TestMergeOnly:
    @pytest.mark.parametrize("text", [
        f"PR {URL} 머지되면", f"{URL} 머지됐는지 확인", "acme/widgets#7 PR 이 MERGED 인지 확인",
    ])
    def test_accepts_plain_merge_conditions(self, text: str) -> None:
        assert is_merge_only(text)

    @pytest.mark.parametrize("text", [
        f"{URL} 머지되고 배포까지 끝나면",
        f"{URL} 머지되면 16:30 에 알려줘",
        f"{URL} 체크 통과 후 머지되면",
        f"{URL} 머지되면 boot.json 확인",
        f"{URL} 상태",
    ])
    def test_rejects_extra_clauses(self, text: str) -> None:
        assert not is_merge_only(text)


class TestDecide:
    def test_merged(self) -> None:
        gh = fake_gh("MERGED", "2000-01-01T00:00:00Z")
        decided = GhPrPrecheck(gh).decide(f"{URL} 머지되면")
        assert decided is not None and decided.state is PrState.MERGED
        assert gh.calls[0][:5] == ["pr", "view", "12", "--repo", "acme/widgets"]

    def test_closed_without_merge(self) -> None:
        decided = GhPrPrecheck(fake_gh("CLOSED")).decide(f"{URL} 머지되면")
        assert decided is not None and decided.state is PrState.CLOSED_UNMERGED

    def test_open(self) -> None:
        decided = GhPrPrecheck(fake_gh("OPEN")).decide(f"{URL} 머지되면")
        assert decided is not None and decided.state is PrState.OPEN

    @pytest.mark.parametrize("gh", [
        fake_gh(returncode=1), fake_gh(stdout="not json"), fake_gh(stdout="[]"),
        fake_gh("MERGED", None), fake_gh("WEIRD"),
    ])
    def test_unexpected_answers_fall_back(self, gh: fake_gh) -> None:
        assert GhPrPrecheck(gh).decide(f"{URL} 머지되면") is None

    def test_undecidable_condition_never_calls_gh(self) -> None:
        gh = fake_gh("MERGED", "x")
        assert GhPrPrecheck(gh).decide(f"{URL} 머지되고 배포되면") is None
        assert gh.calls == []


@pytest.fixture
def queue(database: Database) -> clocked_queue:
    return clocked_queue(database)


def _checker(queue, gh: fake_gh, engine_calls: list, publish, audit):
    def run_check(job, outcome):
        engine_calls.append(job)
        return response(ok=True, body="미사용")

    return WatchJobChecker(
        queue=queue, run_check=run_check, publisher=publish, channels=fake_channel_list(),
        settings=config(), audit=audit,
        now=lambda: queue.clock_time["값"],
    ).with_precheck(GhPrPrecheck(gh))


class TestChecker:
    def test_merged_reports_and_closes_without_engine(self, queue) -> None:
        queue.enqueue("C1", "111.1", f"{URL} 머지되면")
        engine: list = []
        publish, audit = fake_publish(), fake_audit()
        c = _checker(queue, fake_gh("MERGED", "t"), engine, publish, audit)
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert engine == []
        assert [t.splitlines()[0] for _, _, t, _ in publish.post_history] == ["종결"]
        assert queue.due(3000.0, 0) == []
        kinds = [kind for kind, _ in audit.audit_records]
        assert WATCH_FINISHED_KIND in kinds

    def test_closed_unmerged_reports_failure_without_engine(self, queue) -> None:
        queue.enqueue("C1", "111.1", f"{URL} 머지되면")
        engine: list = []
        publish = fake_publish()
        c = _checker(queue, fake_gh("CLOSED"), engine, publish, fake_audit())
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert engine == []
        assert publish.post_history[0][2].startswith("실패")

    def test_open_pr_stays_open_without_engine(self, queue) -> None:
        queue.enqueue("C1", "111.1", f"{URL} 머지되면")
        engine: list = []
        publish = fake_publish()
        c = _checker(queue, fake_gh("OPEN"), engine, publish, fake_audit())
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert engine == []
        assert publish.post_history == []
        assert queue.due(10_000_000.0, 0) != []

    def test_extra_clause_goes_to_engine(self, queue) -> None:
        queue.enqueue("C1", "111.1", f"{URL} 머지되고 배포까지 끝나면")
        engine: list = []
        gh = fake_gh("MERGED", "t")
        c = _checker(queue, gh, engine, fake_publish(), fake_audit())
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert len(engine) == 1
        assert gh.calls == []

    def test_audit_row_marks_the_precheck(self, queue) -> None:
        queue.enqueue("C1", "111.1", f"{URL} 머지되면")
        audit = fake_audit()
        c = _checker(queue, fake_gh("MERGED", "t"), [], fake_publish(), audit)
        queue.clock_time["값"] = 2000.0
        c.check_once()
        checked = [f for kind, f in audit.audit_records if kind == WATCH_CHECKED_KIND]
        assert checked[0]["engine"] == "precheck"
        assert checked[0]["outcome"] == "SUCCEEDED"
