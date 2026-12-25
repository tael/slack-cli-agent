"""Host-side helpers of the issue manager: process start time, private files, the lock and the worktrees."""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from issue_claim import GhFailed
from owner_report import GH_REPO

BRANCH_PREFIX = "im/issue-"
HOOKS_DIR = ".beads/hooks"
_GIB = 1024**3
# Room for one run: a venv with an empty cache, the worktree and the pytest temp dirs, with headroom.
MIN_FREE_BYTES = 2 * _GIB
# Room for one more run beside others: one run peaked at 2.9GB on a small host.
MIN_AVAILABLE_BYTES = 3 * _GIB
MEMINFO = Path("/proc/meminfo")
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


def record_path(state_dir: Path, name: str) -> Path:
    """Where one child run is noted while it lives, a file per run."""
    path = state_dir / "children" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def child_records(state_dir: Path) -> list[Path]:
    """Every run noted as alive. child.json is the single record an earlier daemon wrote."""
    single = state_dir / "child.json"
    return [*([single] if single.exists() else []), *sorted((state_dir / "children").glob("*.json"))]


def child_record(pid: int, name: str) -> dict[str, Any]:
    """What a run record holds: the group, its start time and, for an issue run named issue-N-*, the issue."""
    found = re.match(r"issue-(\d+)-", name)
    return {"pgid": pid, "started": start_time(pid), "issue": int(found[1]) if found else 0, "name": name}


def read_record(record: Path) -> tuple[int, str, int]:
    """The group, start time and issue in a run record; zeros when it is missing or malformed."""
    try:
        found = json.loads(record.read_text(encoding="utf-8"))
        return int(found["pgid"]), str(found["started"]), int(found.get("issue", 0))
    except FileNotFoundError:
        return 0, "", 0
    except (ValueError, KeyError, TypeError):
        log.warning("%s 형식이 달라 지운다", record.name)
        return 0, "", 0


def run_tmp(state_dir: Path, name: str) -> Path:
    """The private TMPDIR of one child run."""
    path = state_dir / "tmp" / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def finish_run(record: Path, tmp: Path) -> None:
    """Drops what a finished child left: its record and its TMPDIR."""
    record.unlink(missing_ok=True)
    shutil.rmtree(tmp, ignore_errors=True)


def run_name(record: Path) -> str:
    """The run a record names; empty when it cannot be read."""
    try:
        return str(json.loads(record.read_text(encoding="utf-8")).get("name", ""))
    except (OSError, ValueError, AttributeError):
        return ""


def sweep_run_tmp(state_dir: Path, keep: set[str]) -> None:
    """Removes every run's TMPDIR except those of the runs named in `keep`, which still live."""
    for path in (state_dir / "tmp").glob("*"):
        if path.name not in keep:
            shutil.rmtree(path, ignore_errors=True)


def private_file(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    return fd


def checkout_head(checkout: Path) -> str:
    cmd = ["git", "-C", str(checkout), "rev-parse", "HEAD"]
    return subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60).stdout.strip()


def checkout_contains(checkout: Path, head: str, commit: str) -> bool:
    """False also for a commit this checkout has not fetched."""
    cmd = ["git", "-C", str(checkout), "merge-base", "--is-ancestor", commit, head]
    return subprocess.run(cmd, capture_output=True, check=False, timeout=60).returncode == 0


def ensure_hooks_path(checkout: Path) -> bool:
    """Sets core.hooksPath to the tracked hooks when it is unset; returns whether it changed anything."""
    cmd = ["git", "-C", str(checkout), "config", "--local", "core.hooksPath"]
    if subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False).stdout.strip():
        return False
    subprocess.run([*cmd, HOOKS_DIR], capture_output=True, timeout=60, check=True)
    log.warning("core.hooksPath 가 없어 %s 로 설정했다", HOOKS_DIR)
    return True


def free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def short_of_disk(free: int) -> bool:
    """Says why in the log when there is too little room to take on a new issue."""
    if free >= MIN_FREE_BYTES:
        return False
    # Rounded down, so a value just short of the limit never reads as the limit.
    shown, needed = (size * 10 // _GIB / 10 for size in (free, MIN_FREE_BYTES))
    log.warning("남은 디스크 %.1fGiB 가 기준 %.1fGiB 보다 적어 새 이슈를 맡지 않는다", shown, needed)
    return True


def available_memory(meminfo: Path = MEMINFO) -> int | None:
    """Memory a new process could get without swapping; None when it cannot be read."""
    try:
        if sys.platform == "darwin":
            cmd = ["sysctl", "-n", "hw.memsize", "kern.memorystatus_level"]
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True)
            total, free_percent = (int(value) for value in done.stdout.split())
            return total * free_percent // 100
        lines = meminfo.read_text().splitlines()
        return next((int(line.split()[1]) * 1024 for line in lines if line.startswith("MemAvailable:")), None)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def short_of_memory(available: int | None) -> bool:
    """Says why in the log when there is too little memory for one more run. Unknown does not hold work back."""
    if available is None or available >= MIN_AVAILABLE_BYTES:
        return False
    shown, needed = (size * 10 // _GIB / 10 for size in (available, MIN_AVAILABLE_BYTES))
    log.warning("남은 메모리 %.1fGiB 가 기준 %.1fGiB 보다 적어 새 이슈를 맡지 않는다", shown, needed)
    return True


def terminate_group(
    pgid: int, proc: subprocess.Popen[bytes] | None,
    clock: Callable[[], float], sleep: Callable[[float], None], grace: float,
) -> None:
    """TERM, a grace period, then KILL, for everything the child started in its session."""

    def alive() -> bool:
        if proc:
            proc.poll()
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        return True

    if not alive():
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGTERM)
    deadline = clock() + grace
    while alive() and clock() < deadline:
        sleep(0.2)
    if alive():
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)
    if proc:
        proc.wait(timeout=30)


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


def sweep_quietly(sweep: Callable[[set[int]], object], open_numbers: Callable[[], set[int]]) -> None:
    """Clearing old worktrees never stops the issue work."""
    try:
        sweep(open_numbers())
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, GhFailed):
        log.exception("작업 폴더 정리를 마치지 못했다")


def guard_quietly(ensure: Callable[[], object]) -> None:
    """A failed hooks setup never stops the issue work."""
    try:
        ensure()
    except (OSError, subprocess.SubprocessError):
        log.exception("core.hooksPath 를 설정하지 못했다")


class GitWorkspace:
    """One worktree per issue, on the PR branch or the manager's branch when the remote has it."""

    def __init__(self, checkout: Path, root: Path, gh: Callable[[list[str]], str] | None = None) -> None:
        self.checkout, self.root, self.gh = checkout, root, gh
        self._kept: dict[int, str] = {}
        # Runs share one repository, and git refuses a second writer of its refs and worktree list.
        self._lock = threading.Lock()

    def _git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        cmd = ["git", "-C", str(cwd), "-c", "core.hooksPath=/dev/null", *args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)

    def _must(self, *args: str) -> None:
        done = self._git(self.checkout, *args)
        done.check_returncode()

    def _has(self, ref: str) -> bool:
        return self._git(self.checkout, "rev-parse", "--verify", "-q", ref).returncode == 0

    def __call__(self, number: int, pr_branch: str) -> Path:
        with self._lock:
            return self._prepare(number, pr_branch)

    def _prepare(self, number: int, pr_branch: str) -> Path:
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

    def _adds_nothing(self, path: Path) -> bool:
        """True when the branch changes files and merging it would leave main as it is, whatever the commit ids."""
        main = "refs/remotes/origin/main"
        if self._git(path, "diff", "--quiet", f"{main}...HEAD").returncode != 1:
            return False
        merged = self._git(path, "merge-tree", "--write-tree", main, "HEAD")
        tree = self._git(path, "rev-parse", f"{main}^{{tree}}").stdout
        return merged.returncode == 0 and merged.stdout == tree

    def _keep_reason(self, path: Path) -> str:
        """Why the worktree still holds work that is on neither main nor the remote; empty when it holds none."""
        if self._git(path, "status", "--porcelain").stdout.strip():
            return "커밋하지 않은 변경이 있다"
        branch = self._git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        main = self._git(path, "cherry", "refs/remotes/origin/main", "HEAD")
        if main.returncode:
            return "main 과 비교하지 못했다"
        if not any(line.startswith("+") for line in main.stdout.splitlines()) or self._adds_nothing(path):
            return ""
        remote = f"refs/remotes/origin/{branch}"
        if self._has(remote) and self._git(path, "merge-base", "--is-ancestor", "HEAD", remote).returncode == 0:
            return ""
        return self._unmerged_reason(path, branch)

    def _unmerged_reason(self, path: Path, branch: str) -> str:
        """Empty when HEAD is the head commit of a merged PR on the branch."""
        if self.gh is None:
            return "main 이나 원격 브랜치에 없는 커밋이 있다"
        head = self._git(path, "rev-parse", "HEAD").stdout.strip()
        cmd = ["pr", "list", "--repo", GH_REPO, "--state", "merged", "--head", branch, "--json", "headRefOid"]
        try:
            merged = {str(pr["headRefOid"]) for pr in json.loads(self.gh(cmd))}
        except (GhFailed, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
            return "머지된 PR 을 조회하지 못했다"
        return "" if head in merged else "main 이나 원격 브랜치에 없는 커밋이 있다"

    def sweep(self, open_numbers: set[int]) -> list[int]:
        """Removes the worktrees of issues no longer open whose work is on main or the remote; returns their numbers."""
        with self._lock:
            return self._sweep(open_numbers)

    def _sweep(self, open_numbers: set[int]) -> list[int]:
        if not self.root.is_dir() or self._git(self.checkout, "fetch", "--prune", "origin").returncode:
            return []
        removed: list[int] = []
        for path in sorted(self.root.glob("issue-*")):
            found = re.fullmatch(r"issue-(\d+)", path.name)
            if not found or int(found[1]) in open_numbers or not (path / ".git").exists():
                continue
            number = int(found[1])
            reason = self._keep_reason(path)
            if reason:
                if self._kept.get(number) != reason:
                    log.warning("이슈 #%s 워크트리를 지우지 않는다: %s", number, reason)
                self._kept[number] = reason
                continue
            self._kept.pop(number, None)
            branch = self._git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            if self._git(self.checkout, "worktree", "remove", str(path)).returncode:
                log.warning("이슈 #%s 워크트리를 지우지 못했다", number)
                continue
            if branch.startswith(BRANCH_PREFIX):
                self._git(self.checkout, "branch", "-D", branch)
            log.info("이슈 #%s 워크트리를 지웠다", number)
            removed.append(number)
        return removed
