"""The issue manager takes on the front of a stall."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import issue_claim
import issue_followup as followup
import issue_manager as im
from issue_manager_support import (
    ELSEWHERE,
    ME,
    FakeRepo,
    Issue,
    World,
    close_on_exit,
    held_elsewhere,
    holds,
    manager,
    pr,
    repo,
    world,
)

__all__ = ["manager", "repo", "world"]


def context(tmp_path: Path, number: int) -> str:
    return (tmp_path / "state" / "context" / f"issue-{number}.md").read_text(encoding="utf-8")


def stall_marks(issue: Issue) -> list[str]:
    return [c["body"] for c in issue.comments if c["body"].startswith("<!-- sca-stall: ")]


def test_a_stalled_blocked_issue_is_unblocked_claimed_and_run(
    manager: im.Manager, repo: FakeRepo, world: World, tmp_path: Path,
) -> None:
    issue = repo.add(1, "status:blocked")
    close_on_exit(world, issue)
    manager.round()
    assert world.runs() == 1 and issue.state == "closed"
    assert "status:blocked" not in issue.labels and len(stall_marks(issue)) == 1
    assert "## 정지 해소" in context(tmp_path, 1)
    assert "스스로 끝나지 않는다: status:blocked" in context(tmp_path, 1)


def test_a_merge_wait_without_change_is_taken_on(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(7)
    repo.prs.append(pr(7))
    manager.round()
    assert world.runs() == 0
    world.now += 31 * 60
    manager.round()
    assert world.runs() == 1
    assert holds(issue) == ""


def test_a_claim_without_a_lease_is_taken_over_once_it_stops_changing(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = held_elsewhere(repo, 1, lease=False, idle=600)
    manager.round()
    assert world.runs() == 0 and holds(issue) == "im-other"
    close_on_exit(world, issue)
    world.now += 31 * 60
    manager.round()
    assert world.runs() == 1 and issue.state == "closed"


@pytest.mark.parametrize("labels", [("wip",), ("epic",)])
def test_a_front_the_claim_tool_refuses_is_still_taken_on(
    manager: im.Manager, repo: FakeRepo, world: World, labels: tuple[str, ...],
) -> None:
    issue = repo.add(1, *labels)
    close_on_exit(world, issue)
    manager.round()
    assert world.runs() == 1 and issue.state == "closed"


def test_one_of_two_issues_waiting_on_each_other_is_taken_on(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    first = repo.add(1, body="<!-- sca-part: 9/1 after=2 -->")
    repo.add(2, body="<!-- sca-part: 9/2 after=1 -->")
    close_on_exit(world, first)
    manager.round()
    assert world.runs() == 1 and first.state == "closed"


def test_the_host_that_claims_second_does_not_run(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1, "status:blocked")
    issue.before_comment = lambda: issue.say("<!-- sca-claim: im-other -->\n<!-- sca-lease: on -->")
    manager.round()
    assert world.runs() == 0 and holds(issue) == "im-other"
    assert "status:blocked" in issue.labels and stall_marks(issue) == []


def test_a_live_lease_is_not_taken_from_the_host_that_got_there_first(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1, "status:blocked")
    args = ["claim", "1", "--lease", "--stalled"]
    assert issue_claim.run(args, repo, ELSEWHERE) == issue_claim.OK
    issue.labels.add("status:blocked")
    manager.round()
    assert world.runs() == 0 and holds(issue) == "im-other"


def test_a_failed_attempt_is_spaced_out_and_leaves_other_issues_to_run(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    stuck = repo.add(1, "status:blocked")
    manager.round()
    assert world.runs() == 1
    stuck.labels.add("status:blocked")
    world.now = stuck.now.timestamp() + 60
    manager.round()
    assert world.runs() == 1
    close_on_exit(world, repo.add(2))
    manager.round()
    assert world.runs() == 2 and repo.issues[2].state == "closed"
    world.now = stuck.now.timestamp() + followup.BACKOFF_BASE_SEC + 1
    manager.round()
    assert world.runs() == 3 and len(stall_marks(stuck)) == 2


def test_the_next_front_is_tried_when_the_first_cannot_be_taken(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    repo.add(1, "status:blocked", "needs-host:other")
    second = repo.add(2, "status:blocked")
    close_on_exit(world, second)
    manager.round()
    assert world.runs() == 1 and second.state == "closed"
    assert "status:blocked" in repo.issues[1].labels


@pytest.mark.parametrize("setup", ["outside", "owner", "busy", "backoff"])
def test_a_front_that_is_not_the_managers_to_work_on_is_left(
    manager: im.Manager, repo: FakeRepo, world: World, setup: str,
) -> None:
    issue = repo.add(1, author="NONE" if setup == "outside" else "OWNER")
    if setup == "owner":
        issue.labels.add("status:blocked")
        issue.say("소유자 조치: 결제 수단 만료 → 카드 교체")
    if setup == "busy":
        world.triage = lambda ask, stopping: {1}
    if setup == "backoff":
        issue.say(followup.backoff_comment("im-box", 24 * 3600, "x"))
        world.now = issue.now.timestamp() + 60
    manager.round()
    world.now += 31 * 60
    manager.round()
    assert world.runs() == 0


def test_a_full_cap_takes_on_only_what_already_holds_a_slot(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    repo.add(1, "status:blocked")
    for number in range(2, 2 + im.WIP_CAP):
        held_elsewhere(repo, number, lease=False, idle=1)
    manager.round()
    assert world.runs() == 0
    world.now += 31 * 60
    close_on_exit(world, repo.issues[2])
    manager.round()
    assert world.runs() == 1 and repo.issues[2].state == "closed"
    assert "status:blocked" in repo.issues[1].labels


def test_an_epic_taken_for_a_stall_is_resumed_after_a_restart(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1, "epic")
    assert issue_claim.run(["claim", "1", "--lease", "--stalled"], repo, ME) == issue_claim.OK
    close_on_exit(world, issue)
    manager.round()
    assert world.runs() == 1 and issue.state == "closed"


def test_a_try_given_up_for_the_cap_still_counts(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1, "status:blocked")
    for number in range(2, 1 + im.WIP_CAP):
        held_elsewhere(repo, number, idle=1)
    late = repo.add(9, "status:blocked")
    late.say("소유자 조치: 결제 수단 만료 → 카드 교체")
    issue.before_comment = lambda: late.labels.add("wip")
    manager.round()
    assert world.runs() == 0 and holds(issue) == ""
    assert len(stall_marks(issue)) == 1
