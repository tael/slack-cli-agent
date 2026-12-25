"""A daemon that died with a run in flight counts as a failed attempt."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import issue_host
import issue_manager as im
from issue_manager_support import FakeRepo, World, manager, marks, repo, world

__all__ = ["manager", "repo", "world"]


def _leave_record(world: World, state: Path, issue: int, started: str | None = None) -> subprocess.Popen[bytes]:
    proc = subprocess.Popen(["sleep", "100"], start_new_session=True)
    world.procs.append(proc)
    state.mkdir(exist_ok=True)
    record = {"pgid": proc.pid, "started": started or issue_host.start_time(proc.pid), "issue": issue}
    (state / "child.json").write_text(json.dumps(record))
    return proc


def test_a_crash_with_a_run_in_flight_counts_as_a_failure(
    manager: im.Manager, repo: FakeRepo, world: World, tmp_path: Path,
) -> None:
    issue = repo.add(1)
    _leave_record(world, tmp_path / "state", 1)
    manager._count_crash(manager.reap_orphan())
    assert len(marks(issue)) == 1


def test_repeated_crashes_reach_the_failure_ladder(
    manager: im.Manager, repo: FakeRepo, world: World, tmp_path: Path,
) -> None:
    issue = repo.add(1)
    for _ in range(3):
        _leave_record(world, tmp_path / "state", 1)
        manager._count_crash(manager.reap_orphan())
    assert len(marks(issue)) == 3
    assert any(c["body"].startswith("<!-- sca-attempt-diagnosis:") for c in issue.comments)


def test_no_record_or_a_closed_issue_is_not_a_crash(manager: im.Manager, repo: FakeRepo, tmp_path: Path) -> None:
    issue = repo.add(1)
    manager._count_crash(manager.reap_orphan())
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "child.json").write_text(json.dumps({"pgid": 0, "started": "", "issue": 1}))
    issue.state = "closed"
    manager._count_crash(manager.reap_orphan())
    assert not marks(issue)
