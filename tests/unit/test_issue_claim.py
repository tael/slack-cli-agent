"""One session holds an issue at a time, though every session signs in as the same account."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import issue_claim
import owner_report

MINE = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "aaaaaaaa-1111-2222-3333-444444444444"}
OTHER = {"BOT_PROFILE": "shinji", "SCA_CLAIM_SESSION_ID": "shinji-1700000000.000100"}


class FakeGh:
    def __init__(self, *labels: str, state: str = "open") -> None:
        self.state = state
        self.labels = set(labels)
        self.assignees: set[str] = set()
        self.comments: list[dict[str, str]] = []
        self.repo_labels: set[str] = set(labels)
        self.writes: list[str] = []
        self.fail_on = ""
        self.before_comment: Callable[[], None] | None = None

    def say(self, body: str, author: str = "OWNER") -> None:
        self.comments.append({"body": body, "author_association": author})

    def __call__(self, cmd: list[str]) -> str:
        step = " ".join(cmd[:2])
        if self.fail_on and self.fail_on in " ".join(cmd):
            raise issue_claim.GhFailed("HTTP 502")
        if step == "label create":
            self._create(cmd[2])
        elif step == "issue comment":
            self.writes.append("comment")
            if self.before_comment:
                self.before_comment()
                self.before_comment = None
            self.say(cmd[cmd.index("--body") + 1])
        elif step == "issue edit":
            self._edit(cmd)
        elif "comments" in cmd[-1]:
            assert "--paginate" in cmd
            return json.dumps([self.comments[:1], self.comments[1:]])
        else:
            labels = [{"name": n} for n in sorted(self.labels)]
            return json.dumps({"state": self.state, "labels": labels})
        return ""

    def _create(self, name: str) -> None:
        if name in self.repo_labels:
            raise issue_claim.GhFailed("already exists")
        self.repo_labels.add(name)

    def _edit(self, cmd: list[str]) -> None:
        self.writes.append("edit")
        options = dict(zip(cmd[3::2], cmd[4::2], strict=True))
        added = [n for n in options.get("--add-label", "").split(",") if n]
        assert set(added) <= self.repo_labels
        self.labels |= set(added)
        self.labels -= set(options.get("--remove-label", "").split(","))
        if "--add-assignee" in options:
            self.assignees.add(options["--add-assignee"])


def _claim(gh: FakeGh, env: dict[str, str] = MINE) -> int:
    return issue_claim.run(["claim", "7"], gh, env)


def _release(gh: FakeGh, *extra: str, env: dict[str, str] = MINE) -> int:
    return issue_claim.run(["release", "7", *extra], gh, env)


def test_claim_marks_the_session_and_labels_the_worker() -> None:
    gh = FakeGh("status:triage", "P1")
    assert _claim(gh) == 0
    assert gh.labels == {"P1", "wip", "assignee:claude-code"}
    assert gh.assignees == {"@me"}
    [comment] = gh.comments
    assert comment["body"].startswith("<!-- sca-claim: aaaaaaaa -->")
    assert "1111" not in comment["body"]


def test_rerun_by_the_same_session_succeeds_without_a_second_marker() -> None:
    gh = FakeGh()
    assert _claim(gh) == 0
    assert _claim(gh) == 0
    assert len(gh.comments) == 1


def test_another_session_is_refused_and_changes_nothing() -> None:
    gh = FakeGh()
    _claim(gh)
    gh.writes.clear()
    assert _claim(gh, OTHER) == 3
    assert gh.writes == []
    assert "assignee:claude-code" in gh.labels


def test_the_loser_of_a_race_leaves_labels_to_the_winner() -> None:
    gh = FakeGh()
    gh.before_comment = lambda: gh.say("<!-- sca-claim: bbbbbbbb -->")
    assert _claim(gh) == 3
    assert gh.writes == ["comment"]
    assert gh.labels == set()


@pytest.mark.parametrize("comment", [
    ("<!-- sca-claim: bbbbbbbb -->", "NONE"),
    ("<!-- sca-claim: bbbbbbbb -->", "CONTRIBUTOR"),
    ("> <!-- sca-claim: bbbbbbbb -->", "OWNER"),
])
def test_outsider_and_quoted_markers_are_ignored(comment: tuple[str, str]) -> None:
    gh = FakeGh()
    gh.say(*comment)
    assert _claim(gh) == 0


def test_release_frees_the_issue_and_leaves_the_next_step() -> None:
    gh = FakeGh()
    _claim(gh)
    assert _release(gh, "--next", "PR 리뷰 반영") == 0
    assert gh.labels == set()
    assert gh.comments[-1]["body"].startswith("<!-- sca-release: aaaaaaaa -->")
    assert "다음 할 일: PR 리뷰 반영" in gh.comments[-1]["body"]
    assert _claim(gh, OTHER) == 0
    assert gh.labels == {"wip", "assignee:shinji"}


def test_claim_replaces_a_leftover_worker_label() -> None:
    gh = FakeGh("assignee:shinji")
    assert _claim(gh) == 0
    assert gh.labels == {"wip", "assignee:claude-code"}


@pytest.mark.parametrize("extra", [(), ("--next", "  ")])
def test_releasing_an_open_issue_needs_the_next_step(extra: tuple[str, ...]) -> None:
    gh = FakeGh()
    _claim(gh)
    gh.writes.clear()
    assert _release(gh, *extra) == 2
    assert gh.writes == []


def test_only_force_releases_another_session() -> None:
    gh = FakeGh()
    _claim(gh)
    assert _release(gh, "--next", "x", env=OTHER) == 3
    assert "wip" in gh.labels
    assert _release(gh, "--next", "x", "--force", env=OTHER) == 0
    assert gh.labels == set()
    assert _claim(gh, OTHER) == 0


def test_closed_issue_can_be_released_without_a_next_step() -> None:
    gh = FakeGh()
    _claim(gh)
    gh.state = "closed"
    assert _release(gh) == 0
    assert gh.labels == set()


def test_label_without_a_marker_needs_force() -> None:
    gh = FakeGh("wip")
    assert _claim(gh) == 3
    assert _release(gh, "--next", "x") == 3
    assert gh.writes == []
    assert _release(gh, "--next", "x", "--force") == 0
    assert _claim(gh) == 0


def test_releasing_a_free_issue_writes_nothing() -> None:
    gh = FakeGh()
    assert _release(gh, "--next", "x") == 0
    assert gh.writes == []


@pytest.mark.parametrize(("labels", "state"), [((), "closed"), (("epic",), "open"), (("status:blocked",), "open")])
def test_unclaimable_issues_are_refused(labels: tuple[str, ...], state: str) -> None:
    gh = FakeGh(*labels, state=state)
    assert _claim(gh) == 3
    assert gh.writes == []


@pytest.mark.parametrize("env", [
    {"CLAUDECODE": "1"},
    {"BOT_PROFILE": "shinji"},
    {"CLAUDE_CODE_SESSION_ID": "aaaaaaaa"},
    {**MINE, "BOT_PROFILE": "other-bot"},
    {**MINE, "SCA_CLAIM_SESSION_ID": "has space"},
])
def test_unknown_session_or_worker_does_not_start(env: dict[str, str]) -> None:
    gh = FakeGh()
    assert _claim(gh, env) == 2
    assert gh.writes == []


@pytest.mark.parametrize("step", ["repos/", "issue comment", "issue edit"])
def test_gh_failure_exits_2_and_a_rerun_converges(step: str) -> None:
    gh = FakeGh()
    gh.fail_on = step
    assert _claim(gh) == 2
    gh.fail_on = ""
    assert _claim(gh) == 0
    assert gh.labels == {"wip", "assignee:claude-code"}
    assert len(gh.comments) == 1


@pytest.mark.parametrize("step", ["issue edit", "issue comment"])
def test_half_done_release_converges_on_rerun(step: str) -> None:
    gh = FakeGh()
    _claim(gh)
    gh.fail_on = step
    assert _release(gh, "--next", "x") == 2
    assert _claim(gh, OTHER) != 0 or step == "issue edit"
    gh.fail_on = ""
    assert _release(gh, "--next", "x") == 0
    assert gh.labels == set()
    assert gh.comments[-1]["body"].startswith("<!-- sca-release: aaaaaaaa -->")


def test_the_report_counts_the_label_a_claim_adds() -> None:
    gh = FakeGh()
    _claim(gh)
    assert owner_report.WIP_LABEL in gh.labels
