"""Waiting for the run's own PR ends as soon as there is something to do."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import issue_claim
import issue_manager as im
import issue_wait_pr as waiter
from issue_manager_support import ELSEWHERE, ME, FakeRepo, World, holds, manager, marks, pr, repo, world

__all__ = ["manager", "repo", "world"]

TOOL_CAP_SEC = 600
CHANGED_AT = 100.0


class Hub(FakeRepo):
    """One claimed issue and its PR, which changes at a given time."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0
        self.pr = {**pr(1), "state": "OPEN"}
        self.open_threads: list[dict[str, Any]] = []
        self.change: Callable[[], None] = lambda: None
        self.refuse_merge = False
        self.add(1)
        issue_claim.run(["claim", "1", "--lease"], self, ME)

    def __call__(self, cmd: list[str]) -> str:
        if cmd[:2] == ["pr", "view"]:
            if self.now >= CHANGED_AT:
                self.change()
            return json.dumps(self.pr)
        if cmd[:2] == ["api", "graphql"]:
            threads = {"nodes": self.open_threads}
            return json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": threads}}}})
        if cmd[:2] == ["pr", "merge"]:
            if self.refuse_merge:
                raise issue_claim.GhFailed("refused")
            assert "--auto" in cmd and "--rebase" in cmd
            self.pr["autoMergeRequest"] = {"enabledAt": "2030-01-01T00:00:00Z"}
            return ""
        return super().__call__(cmd)

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def wait(self, env: dict[str, str] = ME) -> tuple[int, str]:
        clock = waiter.Clock(monotonic=lambda: self.now, sleep=self.sleep, epoch=lambda: self.now)
        return waiter.wait(self, 1, 50, env, clock)


@pytest.fixture
def hub() -> Hub:
    return Hub()


def review(hub: Hub) -> None:
    comment = {"author": {"login": "claude", "__typename": "Bot"}, "authorAssociation": "NONE", "body": "fix this"}
    hub.open_threads = [
        {"id": "T1", "isResolved": False, "path": "a.py", "line": 3, "comments": {"nodes": [comment]}},
    ]


def fail_check(hub: Hub) -> None:
    hub.pr["statusCheckRollup"] = [{"name": "lint", "conclusion": "FAILURE", "detailsUrl": "https://ci/1"}]


@pytest.mark.parametrize(("change", "code", "told"), [
    (review, waiter.WORK_LEFT, ["T1", "a.py:3", "fix this"]),
    (fail_check, waiter.WORK_LEFT, ["lint", "https://ci/1"]),
    (lambda hub: hub.pr.update(mergeable="CONFLICTING"), waiter.WORK_LEFT, ["충돌"]),
    (lambda hub: hub.pr.update(state="MERGED"), waiter.DONE, ["머지됐다"]),
])
def test_a_change_ends_the_wait_within_a_minute(
    hub: Hub, change: Callable[[Hub], None], code: int, told: list[str],
) -> None:
    hub.change = lambda: change(hub)
    ended, text = hub.wait()
    assert ended == code and all(part in text for part in told)
    assert CHANGED_AT <= hub.now <= CHANGED_AT + 60


def test_no_change_ends_before_the_tool_cap_and_says_to_finish(hub: Hub) -> None:
    code, text = hub.wait()
    assert code == waiter.DONE and "실행을 끝낸다" in text
    # A last look may spend its full time on each of the four calls it can make.
    assert hub.now + 4 * waiter.CALL_SEC < TOOL_CAP_SEC


def test_auto_merge_that_went_off_is_set_again(hub: Hub) -> None:
    dropped = iter([None])
    hub.change = lambda: hub.pr.update(autoMergeRequest=next(dropped, hub.pr["autoMergeRequest"]))
    assert hub.wait()[0] == waiter.DONE and hub.pr["autoMergeRequest"]["enabledAt"].startswith("2030")


def test_auto_merge_is_set_even_when_there_is_work_left(hub: Hub) -> None:
    hub.pr["autoMergeRequest"] = None
    review(hub)
    assert hub.wait()[0] == waiter.WORK_LEFT and hub.pr["autoMergeRequest"]


def test_refused_auto_merge_is_not_reported_as_done(hub: Hub) -> None:
    hub.pr["autoMergeRequest"] = None
    hub.refuse_merge = True
    code, text = hub.wait()
    assert code == waiter.UNKNOWN and "refused" in text


@pytest.mark.parametrize(("env", "fields", "code"), [
    (ELSEWHERE, {}, waiter.STOP),
    (ME, {"body": "Refs #2"}, waiter.STOP),
    (ME, {"isDraft": True}, waiter.WORK_LEFT),
])
def test_auto_merge_is_left_off(hub: Hub, env: dict[str, str], fields: dict[str, Any], code: int) -> None:
    hub.pr.update(autoMergeRequest=None, **fields)
    assert hub.wait(env)[0] == code and hub.pr["autoMergeRequest"] is None


def test_a_pr_the_run_left_without_auto_merge_is_armed(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    world.on_exit = lambda: repo.prs.append(pr(1, autoMergeRequest=None, headRefName="im/issue-1"))
    manager.round()
    assert [c[2] for c in repo.calls if c[:2] == ["pr", "merge"]] == ["50"]
    assert not marks(issue) and holds(issue) == ""


@pytest.mark.parametrize("fields", [{"isDraft": True}, {"headRefName": "feat/x"}, {"isCrossRepository": True}])
def test_auto_merge_is_left_off_on_drafts_and_prs_of_others(
    manager: im.Manager, repo: FakeRepo, world: World, fields: dict[str, Any],
) -> None:
    issue = repo.add(1)
    world.on_exit = lambda: repo.prs.append(pr(1, **{"autoMergeRequest": None, "headRefName": "im/issue-1", **fields}))
    manager.round()
    assert not [c for c in repo.calls if c[:2] == ["pr", "merge"]] and len(marks(issue)) == 1
