"""The issue manager takes on the front of a stall."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import issue_claim
import issue_followup as followup
import issue_manager as im
import issue_stall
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


@pytest.mark.parametrize("alias", ["", "box"])
def test_an_issue_a_bot_turn_left_claimed_is_taken_over_without_a_stall(
    manager: im.Manager, repo: FakeRepo, world: World, alias: str,
) -> None:
    issue = repo.add(1)
    bot = {"BOT_PROFILE": "bot", "SCA_CLAIM_SESSION_ID": "bot-1700000000.000100", "SCA_HOST_ALIAS": alias}
    assert issue_claim.run(["claim", "1"], repo, bot) == issue_claim.OK
    manager.round()
    assert world.runs() == 0 and holds(issue) == bot["SCA_CLAIM_SESSION_ID"]
    issue.pass_minutes(31)
    world.now += 31 * 60
    close_on_exit(world, issue)
    manager.round()
    assert world.runs() == 1 and issue.state == "closed"
    assert stall_marks(issue) == [] and len(repo.issues) == 1


def test_a_lease_that_runs_out_during_a_round_is_taken_over_in_the_next_without_a_stall(
    manager: im.Manager, repo: FakeRepo, world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    issue = held_elsewhere(repo, 1, idle=29)
    close_on_exit(world, issue)
    take_over = manager._take_over

    def then_expire(*args: Any) -> Any:
        taken = take_over(*args)
        issue.pass_minutes(2)
        return taken

    monkeypatch.setattr(manager, "_take_over", then_expire)
    manager.round()
    assert world.runs() == 0 and holds(issue) == "im-other"
    manager.round()
    assert world.runs() == 1 and issue.state == "closed"
    assert stall_marks(issue) == [] and len(repo.issues) == 1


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


def ends(issue: Issue) -> list[str]:
    return [c["body"].split("\n", 1)[1] for c in issue.comments if c["body"].startswith("<!-- sca-stall-end: ")]


def causes(repo: FakeRepo) -> list[Issue]:
    return [i for i in repo.issues.values() if i.body.startswith("<!-- sca-stall-cause: ")]


def test_a_stall_that_ends_files_one_issue_for_its_cause_which_is_then_run(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1, "status:blocked")
    close_on_exit(world, issue)
    manager.round()
    assert causes(repo) == []
    world.on_exit = lambda: None
    manager.round()
    [cause] = causes(repo)
    assert "P2" in cause.labels and "이슈 #1 " in cause.body and world.runs() == 2
    assert ends(issue) == [f"정지 해소: 이슈를 종결했다. 원인을 고칠 이슈 #{cause.number} 를 등록했다"]
    manager.round()
    assert len(ends(issue)) == 1 and len(causes(repo)) == 1


def test_a_second_stall_of_the_same_cause_names_the_open_issue(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    first, second = repo.add(1), repo.add(2)
    repo.prs += [{**pr(1), "number": 50}, {**pr(2), "number": 60}]
    manager.round()
    world.now += 31 * 60
    manager.round()
    manager.round()
    assert len(stall_marks(first)) == len(stall_marks(second)) == 1
    first.state = second.state = "closed"
    repo.prs.clear()
    manager.round()
    [cause] = causes(repo)
    assert "PR 머지 대기" in cause.body
    assert ends(first) == [f"정지 해소: 이슈를 종결했다. 원인을 고칠 이슈 #{cause.number} 를 등록했다"]
    assert ends(second) == [f"정지 해소: 이슈를 종결했다. 같은 원인의 이슈 #{cause.number} 가 열려 있다"]


def test_an_outside_issue_carrying_the_tag_does_not_stop_the_filing(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1, "status:blocked")
    repo.add(2, author="NONE", body=issue_stall.cause_tag("status:blocked"))
    close_on_exit(world, issue)
    manager.round()
    manager.round()
    assert [c.author for c in causes(repo)] == ["NONE", "OWNER"]


def test_the_issue_for_a_cause_does_not_file_itself_again(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1, "status:blocked", body=issue_stall.cause_tag("status:blocked"))
    close_on_exit(world, issue)
    manager.round()
    manager.round()
    assert causes(repo) == [issue]
    assert ends(issue) == ["정지 해소: 이슈를 종결했다. 이 이슈가 원인을 다룬다"]


def test_a_stall_tried_twice_is_worded_as_a_report_once_and_ends_once(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1, "status:blocked")
    manager.round()
    issue.labels.add("status:blocked")
    world.now = issue.now.timestamp() + followup.BACKOFF_BASE_SEC + 1
    close_on_exit(world, issue)
    manager.round()
    manager.round()
    told = [body.split("\n")[1] for body in stall_marks(issue)]
    assert told == ["정지: status:blocked", "정지 재시도: status:blocked"]
    assert len(ends(issue)) == 1


def test_raising_the_issue_to_the_owner_ends_the_stall(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1, "status:blocked")

    def raise_to_owner() -> None:
        issue.labels.add("status:blocked")
        issue.say("소유자 조치: 결제 수단 만료 → 카드 교체")

    world.on_exit = raise_to_owner
    manager.round()
    world.on_exit = lambda: None
    manager.round()
    assert issue.state == "open" and len(causes(repo)) == 1
    assert [line.split(".")[0] for line in ends(issue)] == ["정지 해소: 소유자 조치로 올렸다"]


def test_only_the_host_that_tried_last_reports_the_end(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1, "status:blocked")
    manager.round()
    issue.say(issue_stall.comment("im-other", "status:blocked", issue.comments))
    issue.state = "closed"
    manager.round()
    assert ends(issue) == [] and causes(repo) == []


def test_a_failure_to_file_is_tried_again_and_does_not_stop_the_round(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1, "status:blocked")
    close_on_exit(world, issue)
    manager.round()
    other = repo.add(2)
    close_on_exit(world, other)
    repo.fail = lambda cmd: cmd[:2] == ["issue", "create"]
    manager.round()
    assert other.state == "closed" and ends(issue) == []
    repo.fail = lambda cmd: False
    manager.round()
    assert len(ends(issue)) == 1 and len(causes(repo)) == 1


@pytest.mark.parametrize(("one", "other"), [
    ("PR #50 머지 대기", "PR #60 머지 대기"),
    ("선행 이슈 #1 #2 대기", "선행 이슈 #3 대기"),
    ("진행 중 (세션 im-a)", "진행 중 (세션 im-b)"),
    ("진행 중 (세션 im-a, 만료 없는 claim)", "진행 중 (세션 im-b, 만료 없는 claim)"),
])
def test_a_cause_leaves_out_numbers_and_sessions(one: str, other: str) -> None:
    assert issue_stall.cause_of(one) == issue_stall.cause_of(other)
    assert issue_stall.cause_of("진행 중 (세션 im-a)") != issue_stall.cause_of("진행 중 (세션 im-a, 만료 없는 claim)")
