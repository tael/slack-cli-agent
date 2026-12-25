"""The issue manager loop, against a fake gh, a fake claude executable and an injected clock."""

from __future__ import annotations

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
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))

import issue_claim
import issue_manager as im
import owner_report
from test_issue_claim import FakeGh

from slack_cli_agent.core.timezones import KST

REPO_ROOT = Path(__file__).resolve().parents[2]
SID = "im-box"
ME = {"CLAUDECODE": "1", "SCA_CLAIM_SESSION_ID": SID, "SCA_HOST_ALIAS": "box"}
ELSEWHERE = {"CLAUDECODE": "1", "SCA_CLAIM_SESSION_ID": "im-other", "SCA_HOST_ALIAS": "other"}
DONE = {"type": "result", "subtype": "success", "is_error": False, "result": "ok", "session_id": "s"}
# Tracked rather than written per test: macOS scans a new executable on its first run.
FAKE_CLAUDE = REPO_ROOT / "tests" / "fixtures" / "issue_manager" / "claude.sh"


class Issue(FakeGh):
    def __init__(self, number: int, *labels: str, author: str, body: str) -> None:
        super().__init__(*labels)
        self.number, self.author, self.body = number, author, body

    def say(self, body: str, author: str = "OWNER") -> None:
        super().say(body, author)
        self.comments[-1]["id"] = self.number * 1000 + len(self.comments)

    def listing(self) -> dict[str, Any]:
        return {
            "number": self.number, "author_association": self.author, "body": self.body,
            "created_at": f"2030-01-01T00:00:{self.number:02d}Z",
            "labels": [{"name": n} for n in sorted(self.labels)],
        }


class FakeRepo:
    """Several FakeGh issues behind one gh, so claim semantics are the real ones."""

    def __init__(self) -> None:
        self.issues: dict[int, Issue] = {}
        self.prs: list[dict[str, Any]] = []
        self.merged: list[dict[str, Any]] = []
        self.threads: dict[int, list[dict[str, Any]]] = {}
        self.down = False
        self.calls: list[list[str]] = []
        self.fail: Callable[[list[str]], bool] = lambda cmd: False

    def add(self, number: int, *labels: str, author: str = "OWNER", body: str = "do it") -> Issue:
        self.issues[number] = Issue(number, *labels, author=author, body=body)
        return self.issues[number]

    def __call__(self, cmd: list[str]) -> str:
        self.calls.append(cmd)
        if self.down or self.fail(cmd):
            raise issue_claim.GhFailed("HTTP 502")
        text = " ".join(cmd)
        if cmd[:2] == ["pr", "list"]:
            if "merged" in cmd:
                return json.dumps(self.merged)
            return json.dumps(self.prs)
        if cmd[:2] == ["api", "graphql"]:
            nodes = [{"number": n, "reviewThreads": {"nodes": t}} for n, t in self.threads.items()]
            return json.dumps({"data": {"repository": {"pullRequests": {"nodes": nodes}}}})
        if "pulls?state=open" in text:
            return "[[]]"
        if "issues?state=open" in text:
            listed = [i.listing() for i in self.issues.values() if i.state == "open"]
            return json.dumps([listed, [{"number": 99, "pull_request": {}, "labels": []}]])
        if "/labels?" in text:
            names = sorted(set().union(*(i.repo_labels for i in self.issues.values())))
            return json.dumps([[{"name": n} for n in names]])
        if cmd[:2] == ["issue", "close"]:
            self.issues[int(cmd[2])].state = "closed"
            return ""
        if cmd[:2] == ["label", "create"]:
            for issue in self.issues.values():
                issue.repo_labels.add(cmd[2])
            return ""
        return self.issues[self._number(cmd, text)](cmd)

    def _number(self, cmd: list[str], text: str) -> int:
        if found := re.search(r"/issues/comments/(\d+)", text):
            return int(found[1]) // 1000
        if found := re.search(r"/issues/(\d+)", text):
            return int(found[1])
        return int(cmd[2])


class World:
    """Clock, checkout head and the hooks the manager runs on."""

    def __init__(self, tmp_path: Path) -> None:
        self.now = 1_900_000_000.0
        self.head = "aaa"
        self.history: dict[str, set[str]] = {}
        self.slept: list[float] = []
        self.on_sleep: Callable[[], None] = lambda: None
        self.on_wait: Callable[[], None] | None = None
        self.on_exit: Callable[[], None] = lambda: None
        self.fake = tmp_path / "fake"
        self.fake.mkdir()
        self.say(DONE)
        self.work = tmp_path / "work"
        self.work.mkdir()
        self.workspaces: list[tuple[int, str]] = []
        self.triage: Callable[[Any, Callable[[], bool]], set[int]] = lambda ask, stopping: set()
        self.procs: list[subprocess.Popen[bytes]] = []

    def say(self, payload: dict[str, Any], rc: int = 0) -> None:
        (self.fake / "stdout").write_text(json.dumps(payload))
        (self.fake / "rc").write_text(str(rc))

    def runs(self) -> int:
        path = self.fake / "runs"
        return len(path.read_text().splitlines()) if path.exists() else 0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds
        self.on_sleep()

    def wait(self, proc: subprocess.Popen[bytes], seconds: float) -> None:
        self.procs.append(proc)
        if self.on_wait:
            self.on_wait()
        else:
            proc.wait(timeout=30)
            self.on_exit()
        self.now += seconds

    def workspace(self, number: int, branch: str) -> Path:
        self.workspaces.append((number, branch))
        return self.work


@pytest.fixture
def repo() -> FakeRepo:
    return FakeRepo()


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    world = World(tmp_path)
    yield world
    for proc in world.procs:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)


def build(world: World, repo: FakeRepo, tmp_path: Path) -> im.Manager:
    env = {**os.environ, "FAKE_DIR": str(world.fake), "BOT_PROFILE": "x", "CLAUDECODE": "1"}
    config = im.Config(
        alias="box", checkout=REPO_ROOT, state_dir=tmp_path / "state",
        claude=str(FAKE_CLAUDE), env=env,
    )
    ports = im.Ports(
        gh=repo, clock=world.clock, time=world.clock, sleep=world.sleep, wait=world.wait,
        head=lambda: world.head, contains=lambda head, commit: commit in world.history.get(head, set()),
        workspace=world.workspace, jitter=lambda limit: limit / 2,
        triage=lambda ask, stopping: world.triage(ask, stopping),
    )
    return im.Manager(config, ports)


@pytest.fixture
def manager(world: World, repo: FakeRepo, tmp_path: Path) -> im.Manager:
    return build(world, repo, tmp_path)


def holds(issue: Issue) -> str:
    held = issue_claim.holder(issue, issue.number)
    return held.sid if held else ""


def marks(issue: Issue) -> list[str]:
    return [
        c["body"] for c in issue.comments
        if c["body"].startswith("<!-- sca-attempt-fail:") and c["author_association"] == "OWNER"
    ]


def close_on_exit(world: World, issue: Issue) -> None:
    def close() -> None:
        issue.state = "closed"

    world.on_exit = close


def test_no_target_runs_nothing(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    repo.add(1, "epic")
    repo.add(2, "status:blocked")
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


def _held_elsewhere(repo: FakeRepo, number: int, *labels: str, lease: bool = True, idle: float) -> Issue:
    issue = repo.add(number, *labels)
    issue_claim.run(["claim", str(number), *(["--lease"] if lease else [])], repo, ELSEWHERE)
    issue.pass_minutes(idle)
    issue.writes.clear()
    return issue


@pytest.mark.parametrize("busy", [0, 5])
def test_an_expired_lease_of_another_host_is_taken_over_first_even_at_the_cap(
    manager: im.Manager, repo: FakeRepo, world: World, busy: int,
) -> None:
    left = _held_elsewhere(repo, 1, "P2", idle=31)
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
    issue = _held_elsewhere(repo, 1, lease=lease, idle=idle)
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
        repo.add(number, "wip")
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


def test_third_failure_blocks_with_an_action_line(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    issue.say("<!-- sca-attempt-fail: im-x -->", author="NONE")
    for _ in range(2):
        manager.round()
    assert "status:blocked" not in issue.labels and len(marks(issue)) == 2
    manager.round()
    assert "status:blocked" in issue.labels and holds(issue) == "" and world.runs() == 3
    node = {"body": issue.body, "authorAssociation": "OWNER", "comments": {"nodes": [
        {"body": c["body"], "authorAssociation": c["author_association"]} for c in issue.comments]}}
    assert owner_report.action_line(node).startswith("이슈 매니저 자동 처리 3회 실패 →")
    posted = "\n".join(c["body"] for c in issue.comments)
    assert str(world.work) not in posted and platform.node() not in posted

    # The owner lifts the block: the count starts over.
    issue.labels.discard("status:blocked")
    manager.round()
    assert "status:blocked" not in issue.labels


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


def pr(number: int, **fields: Any) -> dict[str, Any]:
    return {
        "number": 50, "body": f"Refs #{number}", "headRefName": "feat/x", "isCrossRepository": False,
        "autoMergeRequest": {"enabledAt": "x"}, "mergeable": "MERGEABLE", "statusCheckRollup": [], **fields,
    }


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


@pytest.mark.parametrize(("age", "runs"), [(im.STUCK_SEC - 60, 0), (im.STUCK_SEC + 60, 1)])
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
    repo.prs.append(pr(1, autoMergeRequest=fresh, statusCheckRollup=[all_green(world, age=im.STUCK_SEC * 4)]))
    assert manager.round() == im.IDLE_SEC and world.runs() == 0


def ask_for_deploy(world: World, issue: Issue, pr_number: int = 50) -> None:
    """The run leaves the comment its prompt describes and ends with the issue open."""
    def comment() -> None:
        template = re.search(r"`(<!-- sca-after-deploy: [^`]*-->)`", (world.fake / "argv").read_text())
        assert template
        issue.say(re.sub(r"<[^!>][^>]*>", str(pr_number), template[1]) + "\n운영 반영 뒤 확인이 남았다")

    world.on_exit = comment


def merged(repo: FakeRepo, number: int = 50) -> None:
    repo.merged.append({"number": number, "mergeCommit": {"oid": "fix"}})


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
    record = {"pgid": proc.pid, "started": im.start_time(proc.pid)}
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
    with im.single_instance(tmp_path / "state") as first, im.single_instance(tmp_path / "state") as second:
        assert first and not second
    with im.single_instance(tmp_path / "state") as third:
        assert third


def test_sigterm_ends_the_group_and_keeps_the_claim(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    (world.fake / "hang").write_text("exec sleep 100\n")
    world.on_wait = lambda: signal.raise_signal(signal.SIGTERM)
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

    def boom() -> float:
        rounds.append(1)
        if len(rounds) == 3:
            manager.stop()
        raise RuntimeError("터졌다")

    monkeypatch.setattr(manager, "round", boom)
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
    workspace = im.GitWorkspace(checkout, tmp_path / "trees")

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
    assert im.checkout_contains(tmp_path, fix, base) and im.checkout_contains(tmp_path, fix, fix)
    assert not im.checkout_contains(tmp_path, base, fix)
    assert not im.checkout_contains(tmp_path, base, "0" * 40)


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
