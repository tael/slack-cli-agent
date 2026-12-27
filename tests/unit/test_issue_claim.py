"""One session holds an issue at a time, though every session signs in as the same account."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any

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
        self.comments: list[dict[str, Any]] = []
        # The server clock: every timestamp and Date header comes from here.
        self.now = datetime(2030, 1, 1, tzinfo=UTC)
        self.date_header = True
        self.before_patch: Callable[[], None] | None = None
        self.repo_labels: set[str] = set(labels)
        self.writes: list[str] = []
        self.fail_on = ""
        self.before_comment: Callable[[], None] | None = None

    def say(self, body: str, author: str = "OWNER") -> None:
        number = 100 + len(self.comments)
        stamp = f"{self.now:%Y-%m-%dT%H:%M:%SZ}"
        self.comments.append({"id": number, "body": body, "author_association": author,
                              "created_at": stamp, "updated_at": stamp})

    def pass_minutes(self, minutes: float) -> None:
        self.now += timedelta(minutes=minutes)

    def _comment(self, path: str) -> dict[str, Any]:
        return next(c for c in self.comments if path.endswith(f"/issues/comments/{c['id']}"))

    def _patch(self, cmd: list[str]) -> str:
        self.writes.append("patch")
        hook, self.before_patch = self.before_patch, None
        if hook:
            hook()
        comment = self._comment(cmd[3])
        assert cmd[4] == "-f"
        body = cmd[5].removeprefix("body=")
        # GitHub keeps updated_at when the body does not change.
        if body != comment["body"]:
            comment.update(body=body, updated_at=f"{self.now:%Y-%m-%dT%H:%M:%SZ}")
        return json.dumps(comment)

    def _get_with_headers(self, path: str) -> str:
        date = f"Date: {format_datetime(self.now, usegmt=True)}\n" if self.date_header else ""
        head = f"HTTP/2.0 200 OK\nCache-Control: private, max-age=60\n{date}Etag: W/\"x\"\n"
        return f"{head}\n{json.dumps(self._comment(path))}"

    def __call__(self, cmd: list[str]) -> str:
        step = " ".join(cmd[:2])
        if self.fail_on and self.fail_on in " ".join(cmd):
            raise issue_claim.GhFailed("HTTP 502")
        if step == "label create":
            self._create(cmd[2])
        elif step == "issue comment":
            self.writes.append("comment")
            hook, self.before_comment = self.before_comment, None
            if hook:
                hook()
            self.say(cmd[cmd.index("--body") + 1])
        elif step == "issue edit":
            self._edit(cmd)
        elif cmd[:2] == ["api", "-X"]:
            assert cmd[2] == "PATCH"
            return self._patch(cmd)
        elif cmd[:2] == ["api", "-i"]:
            return self._get_with_headers(cmd[2])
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
    assert gh.assignees == set()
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
    {**MINE, "BOT_PROFILE": "Bad Name"},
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


A = MINE
B = {"CLAUDECODE": "1", "SCA_CLAIM_SESSION_ID": "bbbbbbbb", "SCA_HOST_ALIAS": "box-b"}
C = {"CLAUDECODE": "1", "SCA_CLAIM_SESSION_ID": "cccccccc", "SCA_HOST_ALIAS": "box-c"}
LA = {**A, "SCA_HOST_ALIAS": "box-a"}


def _lease(gh: FakeGh, env: dict[str, str] = LA) -> int:
    return issue_claim.run(["claim", "7", "--lease"], gh, env)


def _renew(gh: FakeGh, env: dict[str, str] = LA) -> int:
    return issue_claim.run(["renew", "7"], gh, env)


def _check(gh: FakeGh, env: dict[str, str] = LA) -> int:
    return issue_claim.run(["check", "7"], gh, env)


def test_lease_claim_marks_the_second_line_and_the_host() -> None:
    gh = FakeGh()
    assert _lease(gh) == 0
    assert gh.comments[0]["body"].splitlines()[:2] == ["<!-- sca-claim: aaaaaaaa -->", "<!-- sca-lease: on -->"]
    assert gh.labels == {"wip", "assignee:claude-code", "host:box-a"}


def test_an_expired_lease_is_taken_over_and_the_labels_follow() -> None:
    gh = FakeGh()
    _lease(gh)
    gh.pass_minutes(30)
    assert _claim(gh, B) == 0
    assert gh.comments[-1]["body"].splitlines()[1] == "<!-- sca-lease: off takeover=100 -->"
    assert gh.labels == {"wip", "assignee:claude-code", "host:box-b"}
    assert _check(gh, B) == 0


def test_a_lease_short_of_30_minutes_is_refused() -> None:
    gh = FakeGh()
    _lease(gh)
    gh.pass_minutes(29.9)
    gh.writes.clear()
    assert _lease(gh, B) == 3
    assert gh.writes == []


def test_renewing_keeps_the_claim_refused() -> None:
    gh = FakeGh()
    _lease(gh)
    for _ in range(3):
        gh.pass_minutes(20)
        before = gh.comments[0]["updated_at"]
        assert _renew(gh) == 0
        assert gh.comments[0]["updated_at"] != before
        assert _lease(gh, B) == 3


def test_renewing_within_the_same_second_still_changes_the_body() -> None:
    gh = FakeGh()
    _lease(gh)
    bodies = [gh.comments[0]["body"]]
    for _ in range(2):
        assert _renew(gh) == 0
        bodies.append(gh.comments[0]["body"])
    assert len(set(bodies)) == 3
    assert bodies[-1].count("\n") == bodies[-2].count("\n")


def test_a_claim_without_a_lease_never_expires() -> None:
    gh = FakeGh()
    _claim(gh)
    gh.pass_minutes(60 * 24 * 30)
    gh.writes.clear()
    assert _lease(gh, B) == 3
    assert gh.writes == []
    assert _renew(gh) == 3


def test_a_bot_claim_is_a_lease_that_each_rerun_renews() -> None:
    gh = FakeGh()
    assert _claim(gh, OTHER) == 0
    assert gh.labels == {"wip", "assignee:shinji"}
    gh.pass_minutes(20)
    assert _claim(gh, OTHER) == 0
    gh.pass_minutes(20)
    assert _lease(gh, B) == 3
    gh.pass_minutes(10)
    assert _lease(gh, B) == 0
    assert _check(gh, OTHER) == 3


def test_only_one_of_two_takeovers_wins() -> None:
    gh = FakeGh()
    _lease(gh)
    gh.pass_minutes(31)
    results: list[int] = []
    gh.before_comment = lambda: results.append(_lease(gh, C))
    results.append(_lease(gh, B))
    assert results == [0, 3]
    assert gh.labels == {"wip", "assignee:claude-code", "host:box-c"}
    assert _check(gh, C) == 0
    assert _check(gh, B) == 3


@pytest.mark.parametrize("command", ["renew", "check", "release"])
def test_a_taken_over_session_is_refused_and_writes_nothing(command: str) -> None:
    gh = FakeGh()
    _lease(gh)
    gh.pass_minutes(31)
    _lease(gh, B)
    labels = set(gh.labels)
    gh.writes.clear()
    extra = ["--next", "x"] if command == "release" else []
    assert issue_claim.run([command, "7", *extra], gh, LA) == 3
    assert gh.writes == []
    assert gh.labels == labels


def test_a_late_renewal_does_not_undo_a_takeover() -> None:
    gh = FakeGh()
    _lease(gh)
    gh.pass_minutes(31)
    _lease(gh, B)
    gh.comments[0].update(updated_at=f"{gh.now:%Y-%m-%dT%H:%M:%SZ}")
    assert _check(gh, B) == 0
    assert _check(gh) == 3


def test_renew_reports_a_takeover_that_landed_before_its_write() -> None:
    gh = FakeGh()
    _lease(gh)
    gh.pass_minutes(31)
    taken: list[int] = []
    gh.before_patch = lambda: taken.append(_lease(gh, B))
    assert _renew(gh) == 3
    assert taken == [0]


def test_a_second_takeover_targets_the_current_claim() -> None:
    gh = FakeGh()
    _lease(gh)
    gh.pass_minutes(31)
    assert _lease(gh, B) == 0
    gh.pass_minutes(31)
    assert _lease(gh, C) == 0
    assert gh.comments[-1]["body"].splitlines()[1] == "<!-- sca-lease: on takeover=101 -->"
    assert _check(gh) == 3
    assert _check(gh, B) == 3
    assert _check(gh, C) == 0


@pytest.mark.parametrize("marker", [
    "<!-- sca-claim: dddddddd -->\n<!-- sca-lease: on takeover=100 -->",
    "<!-- sca-release: aaaaaaaa -->",
])
def test_outsider_markers_do_not_move_a_lease(marker: str) -> None:
    gh = FakeGh()
    _lease(gh)
    gh.say(marker, "NONE")
    assert _check(gh) == 0


@pytest.mark.parametrize("target", [99, 100])
def test_takeover_markers_of_an_old_claim_or_after_a_release_are_void(target: int) -> None:
    gh = FakeGh()
    _lease(gh)
    if target == 100:
        _release(gh, "--next", "x", env=LA)
    gh.say(f"<!-- sca-claim: dddddddd -->\n<!-- sca-lease: on takeover={target} -->")
    assert _check(gh, {**B, "SCA_CLAIM_SESSION_ID": "dddddddd"}) == 3
    assert _check(gh) == (3 if target == 100 else 0)


def test_without_a_date_header_nothing_expires() -> None:
    gh = FakeGh()
    _lease(gh)
    gh.pass_minutes(600)
    gh.date_header = False
    gh.writes.clear()
    assert _lease(gh, B) == 2
    assert gh.writes == []


@pytest.mark.parametrize("alias", ["", "has space", "a,b", "-x", "x" * 33])
def test_lease_needs_a_well_formed_alias(alias: str) -> None:
    gh = FakeGh()
    assert _lease(gh, {**A, "SCA_HOST_ALIAS": alias}) == 2
    assert gh.writes == []
    assert _claim(gh, {**A, "SCA_HOST_ALIAS": alias}) == 0
    assert gh.labels == {"wip", "assignee:claude-code"}


def test_claim_replaces_and_release_removes_the_host_label() -> None:
    gh = FakeGh("host:old-box")
    assert _claim(gh, LA) == 0
    assert gh.labels == {"wip", "assignee:claude-code", "host:box-a"}
    assert _release(gh, "--next", "x", env=LA) == 0
    assert gh.labels == set()


def test_a_lease_rerun_turns_its_own_claim_into_a_fresh_lease() -> None:
    gh = FakeGh()
    _claim(gh, LA)
    assert _lease(gh) == 0
    assert len(gh.comments) == 1
    assert _renew(gh) == 0
    gh.pass_minutes(31)
    assert _lease(gh) == 0
    assert _lease(gh, B) == 3


def test_check_only_reads() -> None:
    gh = FakeGh()
    assert _check(gh) == 3
    _lease(gh)
    gh.writes.clear()
    assert _check(gh) == 0
    assert gh.writes == []


@pytest.mark.parametrize("command", ["renew", "check"])
def test_renew_and_check_exit_2_when_github_cannot_answer(command: str) -> None:
    gh = FakeGh()
    _lease(gh)
    gh.fail_on = "comments"
    assert issue_claim.run([command, "7"], gh, LA) == 2
