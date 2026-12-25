"""Replays the states that once stopped the issue manager and checks each moves on with nobody stepping in."""

from __future__ import annotations

import sys
from collections.abc import Callable, Collection
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import issue_claim
import issue_followup as followup
import issue_manager as im
import issue_prs
from issue_manager_support import FakeRepo, Issue, World, manager, marks, pr, repo, world

__all__ = ["manager", "repo", "world"]

# Longer than a wait may stay unchanged, so every round sees an old one.
ROUND_GAP_SEC = 31 * 60


def claude_does(world: World, repo: FakeRepo, work: Callable[[Issue], None] | None = None) -> None:
    """Every run closes the issue it was started on, unless `work` says otherwise."""
    def finish() -> None:
        issue = repo.issues[world.workspaces[-1][0]]
        if work:
            work(issue)
        else:
            issue.state = "closed"

    world.on_exit = finish


def drive(world: World, repo: FakeRepo, managers: list[im.Manager], numbers: list[int], rounds: int = 12) -> None:
    """Rounds only: no label, comment or claim is touched from outside."""
    for _ in range(rounds):
        for one in managers:
            one.round()
        if all(repo.issues[n].state == "closed" for n in numbers):
            return
        world.now += ROUND_GAP_SEC
    left = {n: sorted(repo.issues[n].labels) for n in numbers if repo.issues[n].state == "open"}
    pytest.fail(f"still open after {rounds} rounds: {left}")


def failed_three_times(issue: Issue, sid: str) -> None:
    """The comments the failure count used to leave behind, ending in the old block."""
    for _ in range(3):
        issue.say(f"<!-- sca-attempt-fail: {sid} -->\n이슈 매니저 시도 실패: 미종결")
    issue.say(
        f"{followup.BLOCK_MARK}{sid} -->\n이슈 매니저가 3회 실패해 멈춘다.\n"
        "소유자 조치: 이슈 매니저 자동 처리 3회 실패 → 실패 기록을 확인해 원인을 푼 뒤 status:blocked 라벨을 뗀다",
    )


def parts_waiting_on_each_other(repo: FakeRepo) -> list[int]:
    """#921 was left open for a check that its later part #924 makes, and #924 waits for #921 to close."""
    first = repo.add(921, "P1", "status:blocked", body="<!-- sca-part: 920/1 after= -->")
    first.say("구현은 머지됐다. 운영 확인은 #924 에서 한다.")
    failed_three_times(first, "im-other")
    repo.add(924, "P1", body="<!-- sca-part: 920/4 after=921 -->")
    return [921, 924]


def merge_wait_with_review_left(repo: FakeRepo) -> list[int]:
    """#933 had an armed pull request with an open review thread, and its later part waits for it."""
    repo.add(933, "P1", body="<!-- sca-part: 932/1 after= -->")
    repo.add(934, "P1", body="<!-- sca-part: 932/2 after=933 -->")
    repo.prs.append(pr(933))
    thread = {"author": {"login": "claude", "__typename": "Bot"}, "authorAssociation": "NONE", "body": "fix it"}
    repo.threads[50] = [{
        "id": "T1", "isResolved": False, "path": "a.py", "line": 3, "comments": {"nodes": [thread]},
    }]
    return [933, 934]


def test_parts_that_wait_on_each_other_both_finish(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    numbers = parts_waiting_on_each_other(repo)
    claude_does(world, repo)
    drive(world, repo, [manager], numbers)
    assert [number for number, _ in world.workspaces[:2]] == numbers


def answer_review(repo: FakeRepo) -> Callable[[Issue], None]:
    def work(issue: Issue) -> None:
        if issue.number == 933:
            repo.threads.clear()
            repo.prs.clear()
        issue.state = "closed"

    return work


def test_a_merge_wait_with_review_left_is_worked_on_at_once(
    manager: im.Manager, repo: FakeRepo, world: World, tmp_path: Path,
) -> None:
    numbers = merge_wait_with_review_left(repo)
    claude_does(world, repo, answer_review(repo))
    manager.round()
    assert world.workspaces == [(933, "feat/x")]
    assert "fix it" in (tmp_path / "state" / "context" / "issue-933.md").read_text(encoding="utf-8")
    drive(world, repo, [manager], numbers)


def test_the_same_merge_wait_judged_wrongly_again_is_taken_on_as_a_stall(
    manager: im.Manager, repo: FakeRepo, world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The misjudgment is put back, so only the stall check can move the issue."""
    judge = issue_prs.is_waiting

    def blind_to_review(found: dict[str, Any], now: float) -> bool:
        return judge({**found, "unresolved": []}, now)

    monkeypatch.setattr(issue_prs, "is_waiting", blind_to_review)
    monkeypatch.setattr(im, "is_waiting", blind_to_review)
    numbers = merge_wait_with_review_left(repo)
    claude_does(world, repo, answer_review(repo))
    manager.round()
    assert world.runs() == 0
    drive(world, repo, [manager], numbers)


def test_an_issue_failed_by_a_host_without_its_record_is_finished_by_the_host_that_has_it(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    """The state of #929: blocked after three runs on a host that has no record of the turn."""
    issue = repo.add(929, "P1", "status:blocked", "host:box")
    issue.repo_labels.add("host:other")
    failed_three_times(issue, "im-box")
    holder = im.Manager(replace(manager.config, alias="other", state_dir=manager.config.state_dir / "other"),
                        manager.ports)
    ran: list[str] = []

    def work(found: Issue) -> None:
        held = issue_claim.holder(found, found.number)
        assert held is not None
        ran.append(held.sid)
        if held.sid == "im-box":
            found.say("<!-- sca-no-record: box -->\n턴 기록이 없다")
        else:
            found.state = "closed"

    claude_does(world, repo, work)
    # The host without the record goes first: one round unblocks and diagnoses, the next one runs.
    manager.round()
    manager.round()
    assert ran == ["im-box"] and issue.state == "open"
    # Lacking the record is no failure: only the three recorded ones remain.
    assert len(marks(issue)) == 3
    drive(world, repo, [manager, holder], [929])
    assert ran == ["im-box", "im-other"]
    assert "status:blocked" not in issue.labels


def test_a_wait_the_manager_does_not_know_is_taken_on(
    manager: im.Manager, repo: FakeRepo, world: World, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A new rule keeps an issue from being picked, and nothing that words the waits was told of it."""
    pick = im.candidates

    def with_new_rule(
        issues: list[dict[str, Any]], waiting: set[int], revivable: Collection[int] = (),
    ) -> list[dict[str, Any]]:
        return pick([i for i in issues if "hold:new" not in im.names(i)], waiting, revivable)

    monkeypatch.setattr(im, "candidates", with_new_rule)
    repo.add(1, "hold:new")
    repo.add(2, body="<!-- sca-part: 9/2 after=1 -->")
    claude_does(world, repo)
    with caplog.at_level("INFO", logger="issue_manager"):
        drive(world, repo, [manager], [1, 2])
    assert "정지 #1: 스스로 끝나지 않는다: 알 수 없는 이유" in caplog.messages


def test_all_of_them_at_once_leave_nothing_stuck(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    numbers = [*parts_waiting_on_each_other(repo), *merge_wait_with_review_left(repo)]
    claude_does(world, repo, answer_review(repo))
    drive(world, repo, [manager], numbers)
