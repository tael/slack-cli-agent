"""What an idle round of the issue manager says about the issues it left alone."""

from __future__ import annotations

import re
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
    FakeRepo,
    World,
    build,
    close_on_exit,
    held_elsewhere,
    manager,
    merged,
    pr,
    repo,
    world,
)

__all__ = ["manager", "repo", "world"]


@pytest.fixture(autouse=True)
def judge_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests read what a round says about a stall; taking it on is tested next door."""
    monkeypatch.setattr(im.Manager, "_take_stalled", lambda *args: None)


def waits_logged(manager: im.Manager, caplog: pytest.LogCaptureFixture) -> dict[int, str]:
    """One round, and the line it logged for each issue it left alone."""
    caplog.clear()
    with caplog.at_level("INFO", logger="issue_manager"):
        manager.round()
    found = (re.match(r"대기 #(\d+): (.*)", record.getMessage()) for record in caplog.records)
    return {int(line[1]): line[2] for line in found if line}


def stalls_logged(manager: im.Manager, caplog: pytest.LogCaptureFixture) -> set[int]:
    caplog.clear()
    with caplog.at_level("INFO", logger="issue_manager"):
        manager.round()
    found = (re.match(r"정지 #(\d+): ", record.getMessage()) for record in caplog.records)
    return {int(line[1]) for line in found if line}


def test_an_idle_round_says_why_each_open_issue_was_left(
    manager: im.Manager, repo: FakeRepo, world: World, caplog: pytest.LogCaptureFixture,
) -> None:
    repo.add(1, "status:blocked")
    repo.add(2, "epic")
    repo.add(3, "P1", body="<!-- sca-part: 2/1 after=1 -->")
    held_elsewhere(repo, 4, lease=True, idle=1)
    held_elsewhere(repo, 5, lease=False, idle=600)
    repo.add(6).say("<!-- sca-after-deploy: #50 -->")
    merged(repo)
    repo.add(7)
    repo.prs.append({**pr(7), "number": 70})
    repo.add(8, author="NONE")
    repo.add(9)
    world.triage = lambda ask, stopping: {9}
    lines = waits_logged(manager, caplog)
    assert world.runs() == 0 and sorted(lines) == list(range(1, 10))
    assert lines[1] == "status:blocked | 스스로 끝나지 않음"
    assert lines[2] == "하위 이슈 #3 대기 | 스스로 끝나지 않음 | 맨 앞 #1"
    assert lines[3] == "선행 이슈 #1 대기 | 스스로 끝나지 않음 | 맨 앞 #1"
    assert lines[4] == "진행 중 (세션 im-other) | 정상 대기"
    assert lines[5] == "진행 중 (세션 im-other, 만료 없는 claim) | 정상 대기"
    assert lines[6] == "운영 반영 대기 | 정상 대기"
    assert lines[7] == "PR #70 머지 대기 | 정상 대기"
    assert lines[8] == "외부 작성자, 점검이 처리한다 | 정상 대기"
    assert lines[9] == "점검 중 | 정상 대기"


def test_issues_waiting_on_each_other_are_logged_as_a_cycle(
    manager: im.Manager, repo: FakeRepo, caplog: pytest.LogCaptureFixture,
) -> None:
    repo.add(1, body="<!-- sca-part: 9/1 after=2 -->")
    repo.add(2, body="<!-- sca-part: 9/2 after=1 -->")
    lines = waits_logged(manager, caplog)
    assert lines[1] == "선행 이슈 #2 대기 | 스스로 끝나지 않음 | 순환 #1 → #2 → #1"


@pytest.mark.parametrize(("lease", "ends"), [(True, "정상 대기"), (False, "스스로 끝나지 않음")])
def test_a_full_cap_waits_on_the_issues_in_progress(
    manager: im.Manager, repo: FakeRepo, caplog: pytest.LogCaptureFixture, lease: bool, ends: str,
) -> None:
    for number in range(1, 5):
        repo.add(number, "wip")
    if lease:
        held_elsewhere(repo, 5, idle=1)
    else:
        repo.add(5, "wip")
    repo.add(6)
    lines = waits_logged(manager, caplog)
    assert lines[1] == "wip 라벨만 있고 세션 표식이 없다 | 스스로 끝나지 않음"
    assert lines[6].startswith(f"동시 진행 상한 {im.WIP_CAP}건 | {ends}")


@pytest.mark.parametrize(("lease", "expected"), [
    (True, "남은 claim 표식 (세션 im-other) | 정상 대기"),
    (False, "남은 claim 표식 (세션 im-other) | 스스로 끝나지 않음"),
])
def test_a_marker_left_without_the_label_is_named(
    manager: im.Manager, repo: FakeRepo, caplog: pytest.LogCaptureFixture, lease: bool, expected: str,
) -> None:
    held_elsewhere(repo, 1, lease=lease, idle=1).labels.discard("wip")
    assert waits_logged(manager, caplog) == {1: expected}


def test_an_expired_claim_nobody_takes_over_becomes_a_stall_only_once_it_stays(
    manager: im.Manager, repo: FakeRepo, world: World, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held_elsewhere(repo, 1, idle=31)
    monkeypatch.setattr(manager, "_claim", lambda number, *flags: False)
    assert waits_logged(manager, caplog) == {1: "lease 가 만료돼 다음 회차의 이어받기를 기다린다 | 정상 대기"}
    assert stalls_logged(manager, caplog) == set()
    world.now += 31 * 60
    assert stalls_logged(manager, caplog) == {1}


def test_an_exclusion_the_manager_cannot_explain_does_not_end(
    manager: im.Manager, repo: FakeRepo, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo.add(1)
    monkeypatch.setattr(manager, "_claim", lambda number, *flags: False)
    assert waits_logged(manager, caplog) == {1: "알 수 없는 이유 | 스스로 끝나지 않음"}


def test_a_round_that_works_on_an_issue_logs_no_waits(
    manager: im.Manager, repo: FakeRepo, world: World, caplog: pytest.LogCaptureFixture,
) -> None:
    repo.add(1, "status:blocked")
    close_on_exit(world, repo.add(2))
    assert waits_logged(manager, caplog) == {}


def test_an_issue_left_for_another_host_is_named(
    manager: im.Manager, repo: FakeRepo, caplog: pytest.LogCaptureFixture,
) -> None:
    repo.add(1, "needs-host:other")
    repo.add(2).say("<!-- sca-no-record: box -->")
    lines = waits_logged(manager, caplog)
    assert lines == dict.fromkeys((1, 2), "필요한 기록이 있는 다른 장비를 기다린다 | 정상 대기")


def test_a_merge_wait_without_change_becomes_a_stall_across_a_restart(
    manager: im.Manager, repo: FakeRepo, world: World, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    repo.add(7)
    repo.prs.append(pr(7))
    assert stalls_logged(manager, caplog) == set()
    world.now += 31 * 60
    again = build(world, repo, tmp_path)
    repo.prs[0]["mergeable"] = "UNKNOWN"
    assert stalls_logged(again, caplog) == {7}
    repo.prs[0]["statusCheckRollup"] = [{"name": "unit", "status": "IN_PROGRESS"}]
    assert stalls_logged(again, caplog) == set()


def test_a_claim_that_keeps_renewing_is_not_a_stall(
    manager: im.Manager, repo: FakeRepo, world: World, caplog: pytest.LogCaptureFixture,
) -> None:
    held_elsewhere(repo, 1, idle=1)
    assert stalls_logged(manager, caplog) == set()
    world.now += 31 * 60
    issue_claim.run(["renew", "1"], repo, ELSEWHERE)
    assert stalls_logged(manager, caplog) == set()
    world.now += 31 * 60
    assert stalls_logged(manager, caplog) == {1}


ASKED = "소유자 조치: 결제 수단 만료 → 카드 교체"
GAVE_UP = f"{im._BLOCK_MARK}im-box -->\n소유자 조치: 이슈 매니저 자동 처리 3회 실패 → 원인을 푼 뒤 라벨을 뗀다"


@pytest.mark.parametrize(("comments", "author", "stalled"), [
    ([ASKED], "OWNER", False),
    ([GAVE_UP], "OWNER", False),
    ([ASKED, GAVE_UP], "OWNER", False),
    ([GAVE_UP, ASKED], "OWNER", False),
    ([ASKED], "NONE", True),
    ([], "OWNER", True),
])
def test_a_blocked_issue_is_a_stall_unless_the_owner_was_asked(
    manager: im.Manager, repo: FakeRepo, caplog: pytest.LogCaptureFixture,
    comments: list[str], author: str, stalled: bool,
) -> None:
    issue = repo.add(1, "status:blocked")
    for body in comments:
        issue.say(body, author)
    assert stalls_logged(manager, caplog) == ({1} if stalled else set())


def test_an_outside_issue_waits_on_the_issue_that_replaced_it(
    manager: im.Manager, repo: FakeRepo, world: World, caplog: pytest.LogCaptureFixture,
) -> None:
    repo.add(1, author="NONE").say("<!-- sca-triage: im-box issue done -->\n<!-- sca-fix: 2 -->\n옮겼다")
    held_elsewhere(repo, 2, idle=1)
    stalls_logged(manager, caplog)
    world.now += 31 * 60
    assert stalls_logged(manager, caplog) == {2}


def test_an_issue_deferred_to_a_defect_waits_on_that_defect(
    manager: im.Manager, repo: FakeRepo, world: World, caplog: pytest.LogCaptureFixture,
) -> None:
    repo.add(1).say(followup.defer_comment("im-box", 2, "x"))
    held_elsewhere(repo, 2, idle=1)
    assert waits_logged(manager, caplog)[1] == "결함 이슈 #2 처리 대기 | 정상 대기 | 맨 앞 #2"
    world.now += 31 * 60
    assert stalls_logged(manager, caplog) == {2}
