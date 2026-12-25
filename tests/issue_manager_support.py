"""Fakes and fixtures shared by the issue manager tests."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[0] / "unit"))

import issue_claim
import issue_manager as im
from test_issue_claim import FakeGh

REPO_ROOT = Path(__file__).resolve().parents[1]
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

    def __call__(self, cmd: list[str]) -> str:
        reply = super().__call__(cmd)
        if cmd[0] == "api" and cmd[-1].endswith(f"/issues/{self.number}"):
            return json.dumps({**json.loads(reply), "body": self.body})
        return reply

    def listing(self) -> dict[str, Any]:
        return {
            "number": self.number, "author_association": self.author, "body": self.body,
            "created_at": f"2030-01-01T00:00:{self.number:02d}Z", "updated_at": f"after {len(self.comments)}",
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
        if cmd[:2] == ["pr", "merge"]:
            return ""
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
        if cmd[:2] == ["issue", "create"]:
            number = max(self.issues, default=0) + 1
            labels = [cmd[i + 1] for i, c in enumerate(cmd) if c == "--label"]
            self.add(number, *labels, body=cmd[cmd.index("--body") + 1])
            return f"https://github.com/o/r/issues/{number}\n"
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
        self.free = 1 << 40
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
        workspace=world.workspace, free_bytes=lambda: world.free, jitter=lambda limit: limit / 2,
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


def held_elsewhere(repo: FakeRepo, number: int, *labels: str, lease: bool = True, idle: float) -> Issue:
    issue = repo.add(number, *labels)
    issue_claim.run(["claim", str(number), *(["--lease"] if lease else [])], repo, ELSEWHERE)
    issue.pass_minutes(idle)
    issue.writes.clear()
    return issue


def pr(number: int, **fields: Any) -> dict[str, Any]:
    return {
        "number": 50, "body": f"Refs #{number}", "headRefName": "feat/x", "headRefOid": "a", "isCrossRepository": False,
        "isDraft": False,
        "autoMergeRequest": {"enabledAt": "x"}, "mergeable": "MERGEABLE", "statusCheckRollup": [], **fields,
    }


def merged(repo: FakeRepo, number: int = 50) -> None:
    repo.merged.append({"number": number, "mergeCommit": {"oid": "fix"}})
