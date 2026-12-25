"""Host-side helpers of the issue manager: process start time, private files, the lock and the worktrees."""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

BRANCH_PREFIX = "im/issue-"
log = logging.getLogger("issue_manager")


class FetchFailed(Exception):
    """The remote could not be reached while preparing a worktree."""


def start_time(pid: int) -> str:
    """The process start time as ps words it, empty when there is no such process."""
    done = subprocess.run(
        ["ps", "-o", "lstart=", "-p", str(pid)],
        env={**os.environ, "LC_ALL": "C"}, capture_output=True, text=True, timeout=30, check=False,
    )
    return done.stdout.strip()


def child_record(pid: int, name: str) -> dict[str, Any]:
    """What child.json holds: the group, its start time and, for an issue run named issue-N-*, the issue."""
    found = re.match(r"issue-(\d+)-", name)
    return {"pgid": pid, "started": start_time(pid), "issue": int(found[1]) if found else 0}


def read_record(record: Path) -> tuple[int, str, int]:
    """The group, start time and issue in child.json; zeros when it is missing or malformed."""
    try:
        found = json.loads(record.read_text(encoding="utf-8"))
        return int(found["pgid"]), str(found["started"]), int(found.get("issue", 0))
    except FileNotFoundError:
        return 0, "", 0
    except (ValueError, KeyError, TypeError):
        log.warning("child.json 형식이 달라 지운다")
        return 0, "", 0


def private_file(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    return fd


@contextlib.contextmanager
def single_instance(state_dir: Path) -> Iterator[bool]:
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


class GitWorkspace:
    """One worktree per issue, on the PR branch or the manager's branch when the remote has it."""

    def __init__(self, checkout: Path, root: Path) -> None:
        self.checkout, self.root = checkout, root

    def _git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        cmd = ["git", "-C", str(cwd), "-c", "core.hooksPath=/dev/null", *args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)

    def _must(self, *args: str) -> None:
        done = self._git(self.checkout, *args)
        done.check_returncode()

    def _has(self, ref: str) -> bool:
        return self._git(self.checkout, "rev-parse", "--verify", "-q", ref).returncode == 0

    def __call__(self, number: int, pr_branch: str) -> Path:
        path = self.root / f"issue-{number}"
        branch = pr_branch or f"{BRANCH_PREFIX}{number}"
        if self._git(self.checkout, "fetch", "--prune", "origin").returncode:
            raise FetchFailed("git fetch 실패")
        remote = f"refs/remotes/origin/{branch}"
        has_remote = self._has(remote)
        if not (path / ".git").exists():
            self.root.mkdir(parents=True, exist_ok=True)
            self._must("worktree", "prune")
            if self._has(f"refs/heads/{branch}"):
                self._must("worktree", "add", str(path), branch)
            else:
                start = remote if has_remote else "refs/remotes/origin/main"
                self._must("worktree", "add", "--no-track", "-b", branch, str(path), start)
        current = self._git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if has_remote and current == branch and self._git(path, "merge", "--ff-only", remote).returncode:
            log.warning("이슈 #%s 워크트리를 원격 브랜치로 앞당기지 못했다. 로컬 상태를 그대로 쓴다", number)
        return path
