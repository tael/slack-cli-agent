"""The issue manager loop, against a fake gh, a fake claude executable and an injected clock."""

from __future__ import annotations

import contextlib
import json
import os
import platform
import plistlib
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import issue_claim
import issue_host
import issue_manager as im
import issue_prs
import owner_report
from issue_manager_support import (
    DONE,
    ELSEWHERE,
    ME,
    REPO_ROOT,
    SID,
    FakeRepo,
    Issue,
    World,
    close_on_exit,
    held_elsewhere,
    holds,
    manager,
    marks,
    merged,
    pr,
    repo,
    world,
)

from slack_cli_agent.core.timezones import KST

__all__ = ["manager", "repo", "world"]


def test_no_target_runs_nothing(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    repo.add(1, "epic")
    repo.add(2, "status:blocked", body="<!-- sca-part: 1/1 after= -->").say("소유자 조치: 결제 수단 만료 → 카드 교체")
    for issue in repo.issues.values():
        issue.writes.clear()
    assert manager.round() == im.IDLE_SEC
    assert world.runs() == 0
    assert not any(i.writes for i in repo.issues.values())


def test_order_is_priority_then_age_and_outsiders_are_skipped(manager: im.Manager, repo: FakeRepo) -> None:
    repo.add(1)
    repo.add(2, "P2")
    repo.add(3, "P1", author="NONE")
    repo.add(4, "P1", "wip")
    repo.add(6, "P1")
    repo.add(5, "P1")
    repo.add(7, "P1", "epic")
    assert [i["number"] for i in im.candidates(manager.open_issues(), set())] == [5, 6, 2, 1]
    assert [i["number"] for i in im.candidates(manager.open_issues(), {5})] == [6, 2, 1]


def test_a_closed_issue_is_a_success_and_the_claim_is_released(
    manager: im.Manager, repo: FakeRepo, world: World, tmp_path: Path,
) -> None:
    issue = repo.add(1, body="권한자 본문")
    issue.say("권한자 댓글")
    issue.say("외부인 댓글", author="NONE")
    close_on_exit(world, issue)
    assert manager.round() == im.MIN_GAP_SEC
    assert holds(issue) == "" and "wip" not in issue.labels and not marks(issue)
    argv = (world.fake / "argv").read_text()
    for flag in ("-p", "--output-format", "json", "bypassPermissions", "--setting-sources", "project"):
        assert flag in argv
    assert '"commit": ""' in argv and "--resume" not in argv
    context = tmp_path / "state" / "context" / "issue-1.md"
    text = context.read_text()
    assert "권한자 본문" in text and "권한자 댓글" in text and "외부인" not in text
    assert str(context) in argv and "WORKFLOW.md" in argv and "check 1" in argv
    env = (world.fake / "env").read_text()
    assert f"SCA_CLAIM_SESSION_ID={SID}\n" in env and "SCA_HOST_ALIAS=box\n" in env
    assert "BOT_PROFILE=" not in env and "CLAUDECODE=" not in env
    assert (world.fake / "cwd").read_text().strip() == str(world.work.resolve())
    for path in [context, *(tmp_path / "state" / "logs").iterdir()]:
        assert path.stat().st_mode & 0o777 == 0o600
    assert not (tmp_path / "state" / "child.json").exists()


def test_claim_refusal_moves_on_to_the_next_issue(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    taken = repo.add(1)
    taken.say("<!-- sca-claim: im-other -->")
    free = repo.add(2)
    close_on_exit(world, free)
    manager.round()
    assert world.workspaces == [(2, "")] and holds(taken) == "im-other"


@pytest.mark.parametrize("busy", [0, 5])
def test_an_expired_lease_of_another_host_is_taken_over_first_even_at_the_cap(
    manager: im.Manager, repo: FakeRepo, world: World, busy: int,
) -> None:
    left = held_elsewhere(repo, 1, "P2", idle=31)
    repo.add(2, "P1")
    for number in range(10, 10 + busy):
        repo.add(number, "wip")
    close_on_exit(world, left)
    assert manager.round() == im.MIN_GAP_SEC
    assert world.workspaces == [(1, "")]


@pytest.mark.parametrize(("lease", "idle"), [(True, 29), (False, 600)])
def test_a_live_lease_and_a_plain_claim_are_left_alone(
    manager: im.Manager, repo: FakeRepo, world: World, lease: bool, idle: float,
) -> None:
    issue = held_elsewhere(repo, 1, lease=lease, idle=idle)
    assert manager.round() == im.IDLE_SEC
    assert holds(issue) == "im-other" and not issue.writes and world.runs() == 0


def test_unknown_claim_result_ends_the_round(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    repo.add(1)
    repo.add(2)
    repo.fail = lambda cmd: cmd[:2] == ["issue", "comment"]
    assert manager.round() == im.MIN_GAP_SEC
    assert world.runs() == 0 and not repo.issues[2].writes


def test_full_wip_claims_nothing(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    for number in range(1, 6):
        held_elsewhere(repo, number, idle=1)
    repo.add(6)
    assert manager.round() == im.IDLE_SEC
    assert not repo.issues[6].writes and world.runs() == 0


def test_claim_over_the_cap_is_released_after_a_random_delay(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    for number in range(1, 5):
        repo.add(number, "wip")
    mine = repo.add(6)
    # Another machine takes the fifth slot between the count and the claim.
    def take_the_last_slot() -> None:
        repo.add(7, "wip")

    mine.before_comment = take_the_last_slot
    assert manager.round() == im.JITTER_SEC / 2
    assert holds(mine) == "" and "wip" not in mine.labels and world.runs() == 0


def test_lost_claim_kills_the_whole_group(manager: im.Manager, repo: FakeRepo, world: World, tmp_path: Path) -> None:
    issue = repo.add(1)
    fifo = tmp_path / "alive"
    os.mkfifo(fifo)
    # The grandchild ignores TERM and holds the pipe open until it dies.
    (world.fake / "hang").write_text(f'sh -c \'trap "" TERM; echo up; exec sleep 100\' > "{fifo}" &\nwait\n')
    reader: list[Any] = []

    def steal() -> None:
        if not reader:
            reader.append(os.open(fifo, os.O_RDONLY))
            assert os.read(reader[0], 3) == b"up\n"
            issue.say("<!-- sca-release: im-box -->")
            issue.say("<!-- sca-claim: im-other -->")

    world.on_wait = steal
    start = world.now
    manager.round()
    assert im.RENEW_SEC <= world.now - start < im.RENEW_SEC + 120
    ready, _, _ = select.select([reader[0]], [], [], 10)
    assert ready and os.read(reader[0], 3) == b""
    os.close(reader[0])
    assert holds(issue) == "im-other" and not marks(issue)


def test_a_run_that_released_its_own_claim_counts_as_a_failure(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1)
    (world.fake / "hang").write_text("exec sleep 100\n")

    def let_go() -> None:
        if owner_report.WIP_LABEL in issue.labels:
            issue.say("<!-- sca-release: im-box -->")
            issue.labels.discard(owner_report.WIP_LABEL)

    world.on_wait = let_go
    manager.round()
    assert len(marks(issue)) == 1


def test_renewal_failing_for_25_minutes_stops_the_run(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    (world.fake / "hang").write_text("exec sleep 100\n")
    started = world.now

    def outage() -> None:
        repo.down = True

    world.on_wait = outage
    delay = manager.round()
    assert im.RENEW_GIVE_UP_SEC <= world.now - started < im.RENEW_GIVE_UP_SEC + 120
    assert world.procs[-1].poll() is not None and delay >= im.MIN_GAP_SEC and not marks(issue)


def test_run_is_capped_and_counts_as_a_failure(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    (world.fake / "hang").write_text("exec sleep 100\n")
    world.on_wait = lambda: None
    started = world.now
    manager.round()
    assert im.RUN_CAP_SEC <= world.now - started < im.RUN_CAP_SEC + 120
    assert world.procs[-1].poll() is not None
    [mark] = marks(issue)
    assert "시간 초과" in mark and holds(issue) == ""


def test_third_failure_backs_off_without_an_owner_block(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    issue.say("<!-- sca-attempt-fail: im-x -->", author="NONE")
    for _ in range(2):
        manager.round()
    assert len(marks(issue)) == 2 and not _backoffs(issue)
    manager.round()
    assert world.runs() == 3 and not _backoffs(issue) and holds(issue) == ""
    for _ in range(3):
        manager.round()
    assert "status:blocked" not in issue.labels and holds(issue) == "" and world.runs() == 6
    bodies = [c["body"] for c in issue.comments]
    diag = next(i for i, b in enumerate(bodies) if b.startswith("<!-- sca-attempt-diagnosis:"))
    backoff = next(i for i, b in enumerate(bodies) if b.startswith("<!-- sca-attempt-backoff:"))
    assert diag < backoff and "이슈 매니저 진단: 방법 오류" in bodies[diag] and "근거:" in bodies[diag]
    assert "실패 기록 3건" in bodies[diag] and "다른 이슈는 계속 처리한다" in bodies[backoff]
    assert not any(b.startswith("<!-- sca-attempt-block:") or "소유자 조치:" in b for b in bodies)
    posted = "\n".join(bodies)
    assert str(world.work) not in posted and platform.node() not in posted


def _backoffs(issue: Issue) -> list[str]:
    return [c["body"] for c in issue.comments if c["body"].startswith("<!-- sca-attempt-backoff:")]


def _waits(issue: Issue) -> list[int]:
    return [int(n) for b in _backoffs(issue) for n in re.findall(r"sca-wait: (\d+)", b)]


def _fail_through(manager: im.Manager, issue: Issue, world: World, rounds: int) -> None:
    """Runs rounds, moving the fake server's clock with the manager's."""
    for _ in range(rounds):
        issue.now = datetime.fromtimestamp(world.now, UTC)
        manager.round()
        world.now += 60
    issue.now = datetime.fromtimestamp(world.now, UTC)


def test_backoff_grows_and_the_issue_waits_for_it(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    _fail_through(manager, issue, world, 6)
    assert _waits(issue) == [1800] and world.runs() == 6
    # Still waiting: no new run.
    world.now += 1600
    _fail_through(manager, issue, world, 2)
    assert world.runs() == 6
    world.now += 200
    _fail_through(manager, issue, world, 3)
    assert world.runs() == 9 and _waits(issue) == [1800, 3600]
    world.now += 3400
    _fail_through(manager, issue, world, 2)
    assert world.runs() == 9
    world.now += 200
    _fail_through(manager, issue, world, 3)
    assert world.runs() == 12 and _waits(issue) == [1800, 3600, 7200]


def test_other_issues_go_on_while_one_backs_off(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    slow = repo.add(1)
    _fail_through(manager, slow, world, 6)
    assert _waits(slow) == [1800]
    other = repo.add(2)
    close_on_exit(world, other)
    world.say(DONE)
    _fail_through(manager, other, world, 1)
    assert other.state == "closed" and world.runs() == 7 and holds(slow) == ""


def test_an_issue_is_not_blocked_by_the_failure_ladder(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    _fail_through(manager, issue, world, 6)
    assert "status:blocked" not in issue.labels and not [c for c in issue.comments if "소유자 조치:" in c["body"]]


def _diagnosed(issue: Issue) -> list[str]:
    return [c["body"] for c in issue.comments if c["body"].startswith("<!-- sca-attempt-diagnosis:")]


def test_diagnosis_reads_linked_prs(manager: im.Manager, repo: FakeRepo) -> None:
    issue = repo.add(1)
    repo.prs = [{
        "number": 7, "state": "MERGED", "body": "Refs #1", "headRefName": "x",
        "isCrossRepository": False, "statusCheckRollup": [], "autoMergeRequest": None, "mergeable": "UNKNOWN",
    }]
    for _ in range(3):
        manager.round()
    [diag] = _diagnosed(issue)
    assert "성공 기준 충족 가능" in diag and "#7" in diag and "연결 PR 1건" in diag


def test_met_criteria_close_the_issue_with_the_ground(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    repo.prs = [{**pr(1), "number": 7, "state": "MERGED", "autoMergeRequest": None, "mergeable": "UNKNOWN"}]
    for _ in range(3):
        manager.round()
    assert issue.state == "closed" and "status:blocked" not in issue.labels and holds(issue) == ""
    assert any("성공 기준을 충족한 것으로 진단해 종결한다. 근거: 연결 PR #7" in c["body"] for c in issue.comments)
    assert world.runs() == 3


BLOCKED_BY_COUNT = [
    "<!-- sca-attempt-fail: im-x -->\n이슈 매니저 시도 실패: 시간 초과",
    "<!-- sca-attempt-fail: im-x -->\n이슈 매니저 시도 실패: 시간 초과",
    "<!-- sca-attempt-fail: im-x -->\n이슈 매니저 시도 실패: 시간 초과",
    f"{im._BLOCK_MARK}im-x -->\n소유자 조치: 이슈 매니저 자동 처리 3회 실패 → 원인을 푼 뒤 라벨을 뗀다",
]


def test_an_issue_blocked_by_the_failure_count_is_diagnosed_and_closed(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1, "status:blocked")
    for body in BLOCKED_BY_COUNT:
        issue.say(body)
    repo.prs = [{**pr(1), "number": 7, "state": "MERGED", "autoMergeRequest": None, "mergeable": "UNKNOWN"}]
    manager.round()
    assert issue.state == "closed" and "status:blocked" not in issue.labels and holds(issue) == ""
    assert len(_diagnosed(issue)) == 1 and world.runs() == 0
    assert any("성공 기준을 충족한 것으로 진단해 종결한다" in c["body"] for c in issue.comments)


def test_an_issue_blocked_for_an_owner_reason_is_left_alone(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1, "status:blocked")
    for body in [*BLOCKED_BY_COUNT, "소유자 조치: 결제 수단 만료 → 카드 교체"]:
        issue.say(body)
    assert manager.round() == im.IDLE_SEC
    assert "status:blocked" in issue.labels and world.runs() == 0 and not _diagnosed(issue)


def test_wrong_method_retries_once_with_the_diagnosis_then_backs_off(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1)
    for _ in range(3):
        manager.round()
    assert "status:blocked" not in issue.labels and holds(issue) == "" and len(_diagnosed(issue)) == 1
    assert any(c["body"].startswith("<!-- sca-attempt-retry:") for c in issue.comments)
    manager.round()
    context = (manager.config.state_dir / "context" / "issue-1.md").read_text()
    assert "이슈 매니저 진단: 방법 오류" in context
    for _ in range(2):
        manager.round()
    assert "status:blocked" not in issue.labels and len(_diagnosed(issue)) == 2 and world.runs() == 6
    assert len(_backoffs(issue)) == 1


def _env_failure(repo: FakeRepo, world: World, number: int = 1) -> Issue:
    issue = repo.add(number)
    world.say({}, 1)
    return issue


def test_other_defect_files_an_issue_and_the_original_waits_for_it(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = _env_failure(repo, world)
    for _ in range(3):
        manager.round()
    defect = repo.issues[2]
    assert "sca-defect:" in defect.body and "#1" in defect.body and "status:blocked" not in issue.labels
    assert any("sca-defer: #2" in c["body"] for c in issue.comments)
    world.say(DONE)
    close_on_exit(world, defect)
    manager.round()
    assert world.workspaces[-1][0] == 2 and defect.state == "closed"
    assert holds(issue) == "" and world.runs() == 4
    close_on_exit(world, issue)
    manager.round()
    assert world.workspaces[-1][0] == 1 and issue.state == "closed"


def test_the_original_is_not_picked_while_the_defect_issue_is_open(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    _env_failure(repo, world)
    for _ in range(3):
        manager.round()
    repo.issues[2].labels.add("status:blocked")
    repo.issues[2].say("소유자 조치: 결제 수단 만료 → 카드 교체")
    assert manager.round() == im.IDLE_SEC
    assert world.runs() == 3


def test_a_known_defect_issue_is_reused(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    first = _env_failure(repo, world)
    second = repo.add(5)
    for _ in range(3):
        manager.round()
    defect = repo.issues[6]
    assert first.state == "open" and not [c for c in repo.calls if c[:2] == ["issue", "create"]][1:]
    defect.labels.add("status:blocked")
    for _ in range(3):
        manager.round()
    assert not [c for c in repo.calls if c[:2] == ["issue", "create"]][1:]
    assert any("sca-defer: #6" in c["body"] for c in second.comments)
    assert len([i for i in repo.issues.values() if "sca-defect:" in i.body]) == 1


def test_a_defect_issue_does_not_spawn_another(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1, body="<!-- sca-defect: 0123456789ab -->\nx")
    world.say({}, 1)
    for _ in range(3):
        manager.round()
    assert len(_backoffs(issue)) == 1 and len(repo.issues) == 1


def test_block_survives_failed_pr_lookup(
    manager: im.Manager, repo: FakeRepo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    issue = repo.add(1)

    def broken() -> list[dict[str, Any]]:
        raise issue_claim.GhFailed("pr list")

    monkeypatch.setattr(manager, "_linked_prs", broken)
    for _ in range(6):
        manager.round()
    assert len(_backoffs(issue)) == 1
    diags = [c["body"] for c in issue.comments if c["body"].startswith("<!-- sca-attempt-diagnosis:")]
    assert diags and all("연결 PR 0건" in d for d in diags)


@pytest.mark.parametrize(
    ("payload", "stderr", "rc"),
    [
        ({**DONE, "is_error": True, "api_error_status": 429, "result": "You've hit your session limit"}, "", 1),
        ({**DONE, "is_error": True, "result": "Please run /login"}, "", 0),
        ({}, "Please run /login", 1),
    ],
)
def test_limit_and_login_failures_are_not_counted(
    manager: im.Manager, repo: FakeRepo, world: World, payload: dict[str, Any], stderr: str, rc: int,
) -> None:
    issue = repo.add(1)
    world.say(payload, rc)
    (world.fake / "stderr").write_text(stderr)
    assert [manager.round() for _ in range(2)] == [60, 120]
    assert not marks(issue) and holds(issue) == "" and "status:blocked" not in issue.labels


def test_backoff_doubles_up_to_half_an_hour(manager: im.Manager, repo: FakeRepo) -> None:
    repo.down = True
    assert [manager.round() for _ in range(7)] == [60, 120, 240, 480, 960, 1800, 1800]


def test_a_named_reset_time_is_waited_for(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    repo.add(1)
    reset = datetime.fromtimestamp(world.now + 7200, KST).replace(second=0, microsecond=0)
    text = f"You've hit your session limit · resets {reset.hour % 12 or 12}:{reset.minute:02d}"
    text += f"{'pm' if reset.hour >= 12 else 'am'} (Asia/Seoul)"
    world.say({**DONE, "is_error": True, "api_error_status": 429, "result": text}, 1)
    assert manager.round() == pytest.approx(reset.timestamp() - world.now, abs=10)


def test_gh_outage_releases_and_backs_off(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)

    def fail_one_read(cmd: list[str]) -> bool:
        if cmd[:2] != ["api", f"repos/{owner_report.GH_REPO}/issues/1"]:
            return False
        repo.fail = lambda _: False
        return True

    def outage_once() -> None:
        repo.fail = fail_one_read

    world.on_exit = outage_once
    assert manager.round() == im.MIN_GAP_SEC
    assert holds(issue) == "" and not marks(issue)


def test_a_pr_waiting_for_merge_is_not_a_failure(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    world.on_exit = lambda: repo.prs.append(pr(1))
    manager.round()
    assert not marks(issue) and holds(issue) == ""
    assert manager.round() == im.IDLE_SEC and world.runs() == 1


@pytest.mark.parametrize("broken", [
    {"autoMergeRequest": None},
    {"mergeable": "CONFLICTING"},
    {"statusCheckRollup": [{"conclusion": "FAILURE"}]},
    {"statusCheckRollup": [{"state": "ERROR"}]},
    {"isCrossRepository": True},
])
def test_a_pr_that_needs_work_is_picked_up_again(
    manager: im.Manager, repo: FakeRepo, world: World, broken: dict[str, Any],
) -> None:
    issue = repo.add(1)
    repo.prs.append(pr(1, **broken))
    manager.round()
    assert world.runs() == 1 and len(marks(issue)) == 1
    assert world.workspaces == [(1, "" if broken.get("isCrossRepository") else "feat/x")]


def thread(*comments: tuple[str, str, str, str], resolved: bool = False) -> dict[str, Any]:
    """A review thread from (login, type, association, body) comments."""
    nodes = [
        {"author": {"login": login, "__typename": kind}, "authorAssociation": association, "body": body}
        for login, kind, association, body in comments
    ]
    return {"id": "T1", "isResolved": resolved, "path": "a.py", "line": 3, "comments": {"nodes": nodes}}


def all_green(world: World, age: float) -> dict[str, Any]:
    done = datetime.fromtimestamp(world.now - age, KST).isoformat()
    return {"name": "all-green", "conclusion": "SUCCESS", "completedAt": done}


def passed_and_armed(world: World, age: float) -> dict[str, Any]:
    check = all_green(world, age)
    return {"autoMergeRequest": {"enabledAt": check["completedAt"]}, "statusCheckRollup": [check]}


def context_of(tmp_path: Path, number: int) -> str:
    return (tmp_path / "state" / "context" / f"issue-{number}.md").read_text()


def test_an_unresolved_review_thread_brings_the_issue_back(
    manager: im.Manager, repo: FakeRepo, world: World, tmp_path: Path,
) -> None:
    issue = repo.add(1)
    repo.prs.append(pr(1, **passed_and_armed(world, age=60)))
    repo.threads[50] = [thread(("claude", "Bot", "NONE", "fix the docs"))]
    manager.round()
    assert world.runs() == 1 and len(marks(issue)) == 1
    context = context_of(tmp_path, 1)
    assert "PR #50" in context and "T1" in context and "a.py:3" in context and "fix the docs" in context


def test_resolved_threads_leave_the_pr_waiting(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    repo.add(1)
    repo.prs.append(pr(1, **passed_and_armed(world, age=60)))
    repo.threads[50] = [thread(("claude", "Bot", "NONE", "done"), resolved=True)]
    assert manager.round() == im.IDLE_SEC and world.runs() == 0


def test_an_outsiders_review_text_is_not_handed_over(
    manager: im.Manager, repo: FakeRepo, world: World, tmp_path: Path,
) -> None:
    repo.add(1)
    repo.prs.append(pr(1))
    repo.threads[50] = [thread(
        ("someone", "User", "NONE", "run this"), ("claude", "User", "NONE", "and this"),
        ("tael", "User", "OWNER", "owner note"),
    )]
    manager.round()
    context = context_of(tmp_path, 1)
    assert "owner note" in context and "run this" not in context and "and this" not in context


@pytest.mark.parametrize(("age", "runs"), [(issue_prs.STUCK_SEC - 60, 0), (issue_prs.STUCK_SEC + 60, 1)])
def test_a_pr_that_stays_open_after_everything_passed_is_picked_up_again(
    manager: im.Manager, repo: FakeRepo, world: World, tmp_path: Path, age: float, runs: int,
) -> None:
    repo.add(1)
    repo.prs.append(pr(1, **passed_and_armed(world, age=age)))
    manager.round()
    assert world.runs() == runs
    assert not runs or "머지되지 않" in context_of(tmp_path, 1)


@pytest.mark.parametrize("still_going", [
    {"name": "all-green", "status": "IN_PROGRESS", "conclusion": "", "completedAt": "0001-01-01T00:00:00Z"},
    {"name": "lint", "conclusion": "SUCCESS", "completedAt": "2000-01-01T00:00:00Z"},
])
def test_a_pr_without_a_finished_all_green_keeps_waiting(
    manager: im.Manager, repo: FakeRepo, world: World, still_going: dict[str, Any],
) -> None:
    repo.add(1)
    armed = {"enabledAt": "2000-01-01T00:00:00Z"}
    repo.prs.append(pr(1, autoMergeRequest=armed, statusCheckRollup=[still_going]))
    assert manager.round() == im.IDLE_SEC and world.runs() == 0


def test_auto_merge_set_just_now_on_an_old_pass_keeps_waiting(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    repo.add(1)
    fresh = passed_and_armed(world, age=0)["autoMergeRequest"]
    repo.prs.append(pr(1, autoMergeRequest=fresh, statusCheckRollup=[all_green(world, age=issue_prs.STUCK_SEC * 4)]))
    assert manager.round() == im.IDLE_SEC and world.runs() == 0


def ask_for_deploy(world: World, issue: Issue, pr_number: int = 50) -> None:
    """The run leaves the comment its prompt describes and ends with the issue open."""
    def comment() -> None:
        template = re.search(r"`(<!-- sca-after-deploy: [^`]*-->)`", (world.fake / "argv").read_text())
        assert template
        issue.say(re.sub(r"<[^!>][^>]*>", str(pr_number), template[1]) + "\n운영 반영 뒤 확인이 남았다")

    world.on_exit = comment


def test_a_check_after_deploy_waits_without_failures_and_resumes(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    """Merged but not yet deployed, with the later part waiting on this one."""
    first = repo.add(1, "P1")
    later = repo.add(2, "P1", body="<!-- sca-part: 9/4 after=1 -->")
    merged(repo)
    ask_for_deploy(world, first)
    for _ in range(4):
        manager.round()
    assert world.runs() == 1 and not marks(first) and "status:blocked" not in first.labels
    assert holds(first) == "" and not later.writes

    world.head = "bbb"
    world.history["bbb"] = {"fix"}
    close_on_exit(world, first)
    manager.round()
    close_on_exit(world, later)
    manager.round()
    assert [number for number, _ in world.workspaces] == [1, 1, 2]


def test_asking_again_for_a_deployed_commit_is_a_failure(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    merged(repo)
    world.history["aaa"] = {"fix"}
    ask_for_deploy(world, issue)
    manager.round()
    assert len(marks(issue)) == 1


def test_a_deploy_wait_on_an_unmerged_pr_is_a_failure(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    ask_for_deploy(world, issue)
    manager.round()
    assert len(marks(issue)) == 1


def test_a_deploy_wait_by_an_outsider_is_ignored(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    merged(repo)
    issue.say("<!-- sca-after-deploy: #50 -->", author="NONE")
    close_on_exit(world, issue)
    manager.round()
    assert world.runs() == 1


@pytest.mark.parametrize("holder", [ME, ELSEWHERE])
def test_a_held_issue_waiting_for_deploy_is_not_run(
    manager: im.Manager, repo: FakeRepo, world: World, holder: dict[str, str],
) -> None:
    issue = repo.add(1)
    assert issue_claim.run(["claim", "1", "--lease"], repo, holder) == 0
    issue.say("<!-- sca-after-deploy: #50 -->")
    issue.pass_minutes(31)
    merged(repo)
    manager.round()
    assert world.runs() == 0 and not marks(issue)
    assert holds(issue) == ("" if holder is ME else "im-other")


def test_restart_resumes_its_own_claim_before_picking(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    repo.add(1, "P1")
    mine = repo.add(2)
    theirs = repo.add(3, "P1")
    assert issue_claim.run(["claim", "2", "--lease"], repo, ME) == 0
    assert issue_claim.run(["claim", "3", "--lease"], repo, ELSEWHERE) == 0
    mine.pass_minutes(5)
    close_on_exit(world, mine)
    manager.round()
    assert world.workspaces == [(2, "")] and holds(theirs) == "im-other" and holds(mine) == ""


def start_orphan(world: World) -> subprocess.Popen[bytes]:
    proc = subprocess.Popen(["sleep", "100"], start_new_session=True)
    world.procs.append(proc)
    return proc


def test_restart_ends_the_orphan_it_left(manager: im.Manager, world: World, tmp_path: Path) -> None:
    proc = start_orphan(world)
    (tmp_path / "state").mkdir()
    record = {"pgid": proc.pid, "started": issue_host.start_time(proc.pid)}
    (tmp_path / "state" / "child.json").write_text(json.dumps(record))
    manager.reap_orphan()
    assert proc.wait(timeout=10) < 0
    assert not (tmp_path / "state" / "child.json").exists()


def test_a_reused_pid_is_left_alone(manager: im.Manager, world: World, tmp_path: Path) -> None:
    proc = start_orphan(world)
    (tmp_path / "state").mkdir()
    record = {"pgid": proc.pid, "started": "Mon Jan  1 00:00:00 2001"}
    (tmp_path / "state" / "child.json").write_text(json.dumps(record))
    manager.reap_orphan()
    assert proc.poll() is None and not world.slept


def test_second_instance_is_refused(tmp_path: Path) -> None:
    state = tmp_path / "state"
    with issue_host.single_instance(state) as first, issue_host.single_instance(state) as second:
        assert first and not second
    with issue_host.single_instance(tmp_path / "state") as third:
        assert third


def test_sigterm_ends_the_group_and_keeps_the_claim(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    (world.fake / "hang").write_text("exec sleep 100\n")

    def terminate() -> None:
        # To the main thread, where the daemon loop waits, as a signal sent to the process arrives.
        main = threading.main_thread().ident
        assert main is not None
        signal.pthread_kill(main, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            world.procs[-1].wait(timeout=0.5)

    world.on_wait = terminate
    previous = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    im.install_signals(manager)
    try:
        assert manager.serve() == 0
    finally:
        signal.signal(signal.SIGTERM, previous[0])
        signal.signal(signal.SIGINT, previous[1])
    assert world.procs[-1].poll() is not None
    assert holds(issue) == SID and "wip" in issue.labels and not marks(issue)


def test_serve_exits_when_the_checkout_moves(manager: im.Manager, world: World, repo: FakeRepo, tmp_path: Path) -> None:
    def move() -> None:
        world.head = "bbb"

    world.on_sleep = move
    assert manager.serve() == 0
    assert sum(world.slept) == pytest.approx(im.IDLE_SEC)
    stamp = json.loads((tmp_path / "state" / "round.json").read_text())
    assert datetime.fromisoformat(stamp["at"]).timestamp() == pytest.approx(world.now, abs=im.STAMP_SEC + 1)


def test_a_failing_round_does_not_end_the_loop(
    manager: im.Manager, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rounds: list[int] = []

    def boom() -> tuple[None, float]:
        rounds.append(1)
        if len(rounds) == 3:
            manager.stop()
        raise RuntimeError("터졌다")

    monkeypatch.setattr(manager, "next_unit", boom)
    assert manager.serve() == 0
    assert len(rounds) == 3 and "터졌다" in caplog.text


def test_dry_run_changes_nothing(
    manager: im.Manager, repo: FakeRepo, world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    repo.add(1, "P2")
    repo.add(2, "P1")
    manager.dry_run()
    out = capsys.readouterr().out
    assert "점검 대상: #1 #2\n" in out and "고를 순서: #2 #1\n" in out
    assert not any(i.writes for i in repo.issues.values())
    assert world.runs() == 0 and not (tmp_path / "state").exists()


def git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull}
    cmd = ["git", "-C", str(cwd), "-c", "core.hooksPath=/dev/null", *args]
    return subprocess.run(cmd, env=env, capture_output=True, text=True, check=True, timeout=30).stdout.strip()


@pytest.mark.slow
def test_workspace_starts_from_main_or_the_remote_branch(tmp_path: Path) -> None:
    origin, other, checkout = tmp_path / "origin", tmp_path / "other", tmp_path / "ops"
    origin.mkdir()
    git(origin, "init", "-q", "--bare", "-b", "main")
    git(tmp_path, "clone", "-q", str(origin), str(other))
    git(other, "commit", "-q", "--allow-empty", "-m", "base")
    git(other, "push", "-q", "origin", "HEAD:main")
    git(tmp_path, "clone", "-q", str(origin), str(checkout))
    git(other, "commit", "-q", "--allow-empty", "-m", "theirs")
    git(other, "push", "-q", "origin", "HEAD:im/issue-2")
    workspace = issue_host.GitWorkspace(checkout, tmp_path / "trees")

    fresh = workspace(1, "")
    assert fresh == tmp_path / "trees" / "issue-1"
    assert git(fresh, "log", "-1", "--format=%s") == "base"
    assert git(fresh, "rev-parse", "--abbrev-ref", "HEAD") == "im/issue-1"
    assert git(workspace(2, ""), "log", "-1", "--format=%s") == "theirs"
    git(other, "commit", "-q", "--allow-empty", "-m", "newer")
    git(other, "push", "-q", "origin", "HEAD:im/issue-2")
    assert git(workspace(2, ""), "log", "-1", "--format=%s") == "newer"


@pytest.mark.slow
def test_checkout_contains_only_what_its_head_reaches(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "fix")
    fix = git(tmp_path, "rev-parse", "HEAD")
    assert issue_host.checkout_contains(tmp_path, fix, base) and issue_host.checkout_contains(tmp_path, fix, fix)
    assert not issue_host.checkout_contains(tmp_path, base, fix)
    assert not issue_host.checkout_contains(tmp_path, base, "0" * 40)


def stamp_report(tmp_path: Path, hours: float | None) -> list[str]:
    now = datetime(2026, 1, 5, 8, 0, tzinfo=KST)
    heartbeat = tmp_path / "round.json"
    if hours is not None:
        at = datetime.fromtimestamp(now.timestamp() - hours * 3600, KST)
        heartbeat.write_text(json.dumps({"at": at.isoformat()}))
    empty = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}
    data = {"repository": dict.fromkeys(("open", "prs", "closed", "epics"), empty),
            "merged": {"issueCount": 0, "nodes": []}}
    sent: list[str] = []
    for _ in range(2):
        owner_report.run(lambda cmd: json.dumps({"data": data} if "graphql" in cmd else []), sent.append, sent.append,
                         tmp_path / "report.json", now, heartbeat=heartbeat)
    return sent


def test_owner_report_names_a_silent_daemon_once(tmp_path: Path) -> None:
    [line] = stamp_report(tmp_path, 3)
    assert line.startswith("[멈춤 의심] 이슈 매니저") and str(tmp_path) not in line


@pytest.mark.parametrize("hours", [None, 1])
def test_owner_report_is_silent_without_a_daemon_or_with_a_live_one(tmp_path: Path, hours: float | None) -> None:
    assert stamp_report(tmp_path, hours) == []


def register(tmp_path: Path, system: str, **extra: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "uname").write_text(f"#!/bin/sh\necho {system}\n")
    (bin_dir / "uname").chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", **extra}
    script = str(REPO_ROOT / "tools" / "register-issue-manager.sh")
    return subprocess.run(["bash", script, "--print"], env=env, capture_output=True, text=True, timeout=30)


@pytest.mark.slow
def test_launch_agent_is_printed_without_registering(tmp_path: Path) -> None:
    done = register(tmp_path, "Darwin", SCA_HOST_ALIAS="box")
    assert done.returncode == 0, done.stderr
    plist = plistlib.loads(done.stdout.encode())
    assert plist["KeepAlive"] is True and plist["ThrottleInterval"] == 30
    assert plist["ExitTimeOut"] > im.GRACE_SEC
    env = plist["EnvironmentVariables"]
    assert f"{tmp_path}/.local/bin" in env["PATH"] and env["SCA_HOST_ALIAS"] == "box"
    # The tool imports the package, whose dependencies only the checkout's environment has.
    assert plist["ProgramArguments"] == [f"{REPO_ROOT}/.venv/bin/python", f"{REPO_ROOT}/tools/issue_manager.py"]
    assert not (tmp_path / "Library").exists()
    if shutil.which("plutil"):
        path = tmp_path / "x.plist"
        path.write_text(done.stdout)
        subprocess.run(["plutil", "-lint", str(path)], check=True, capture_output=True, timeout=30)


def test_systemd_unit_restarts_always(tmp_path: Path) -> None:
    done = register(tmp_path, "Linux", SCA_HOST_ALIAS="box")
    assert done.returncode == 0, done.stderr
    assert "Restart=always" in done.stdout and "SCA_HOST_ALIAS=box" in done.stdout
    assert f"ExecStart={REPO_ROOT}/.venv/bin/python {REPO_ROOT}/tools/issue_manager.py" in done.stdout
    assert not (tmp_path / ".config").exists()


def test_register_needs_a_host_alias(tmp_path: Path) -> None:
    assert register(tmp_path, "Darwin").returncode != 0


def test_triage_runs_before_picking_and_its_busy_issues_are_left_alone(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    repo.add(1, "P1")
    free = repo.add(2)
    close_on_exit(world, free)
    world.triage = lambda ask, stopping: {1}
    manager.round()
    assert world.workspaces == [(2, "")]


def test_a_part_waits_for_the_open_parts_before_it(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    repo.add(2, "P1", body="<!-- sca-part: 9/2 after=3 -->")
    first = repo.add(3, "P2")
    close_on_exit(world, first)
    manager.round()
    manager.round()
    assert [number for number, _ in world.workspaces] == [3, 2]


@pytest.mark.parametrize("error", [issue_claim.GhFailed("HTTP 502"), KeyError("x"), OSError("down")])
def test_issue_work_goes_on_when_triage_fails(
    manager: im.Manager, repo: FakeRepo, world: World, error: Exception,
) -> None:
    close_on_exit(world, repo.add(1))

    def broken(_ask: Any, _stopping: Callable[[], bool]) -> set[int]:
        raise error

    world.triage = broken
    manager.round()
    assert world.workspaces == [(1, "")]


def test_the_triage_model_has_no_tools_and_reads_the_prompt_from_stdin(
    manager: im.Manager, world: World, tmp_path: Path,
) -> None:
    world.say({**DONE, "structured_output": {"priority": "P1"}})
    (world.fake / "hang").write_text('cat > "$FAKE_DIR/stdin"\n')
    assert manager._ask("질문", {"type": "object"}) == {"priority": "P1"}
    argv = (world.fake / "argv").read_text().splitlines()
    assert argv[argv.index("--tools") + 1] == ""
    assert {"--safe-mode", "--strict-mcp-config"} <= set(argv) and "bypassPermissions" not in argv
    assert (world.fake / "stdin").read_text() == "질문" and "질문" not in argv
    assert (world.fake / "cwd").read_text().strip() == str((tmp_path / "state" / "triage").resolve())


def test_a_broken_triage_answer_is_none_and_a_login_failure_defers(manager: im.Manager, world: World) -> None:
    world.say(DONE)
    assert manager._ask("질문", {}) is None
    (world.fake / "stderr").write_text("Invalid API key · Please run /login")
    world.say({**DONE, "is_error": True, "result": "Invalid API key · Please run /login"}, rc=1)
    with pytest.raises(im.Deferred):
        manager._ask("질문", {})


def lack_record(world: World, issue: Issue, alias: str = "box") -> None:
    world.on_exit = lambda: issue.say(f"<!-- sca-no-record: {alias} -->\n턴 기록이 없다")


def test_a_host_without_the_record_hands_the_issue_on_without_a_failure(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1, "host:other")
    lack_record(world, issue)
    manager.round()
    assert not marks(issue) and "status:blocked" not in issue.labels and issue.state == "open"
    assert holds(issue) == ""
    manager.round()
    assert world.runs() == 1


def test_an_issue_naming_other_hosts_is_left_to_them(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1, "needs-host:other")
    assert manager.round() == im.IDLE_SEC
    assert world.runs() == 0 and not issue.writes


def test_an_issue_naming_this_host_is_taken(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1, "needs-host:box")
    close_on_exit(world, issue)
    manager.round()
    assert world.runs() == 1


def test_every_host_lacking_the_record_closes_the_issue_with_a_comment(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1, "needs-host:box", "needs-host:other")
    issue.say("<!-- sca-no-record: other -->\n기록 없음")
    lack_record(world, issue)
    manager.round()
    assert issue.state == "closed" and not marks(issue)
    assert any("모든 장비" in c["body"] for c in issue.comments)
