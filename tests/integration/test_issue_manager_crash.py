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


def _leave_tmp(state: Path, name: str) -> Path:
    path = state / "tmp" / name
    path.mkdir(parents=True)
    (path / "junk").write_text("x")
    return path


def test_a_killed_run_leaves_no_tmp_after_restart(
    manager: im.Manager, repo: FakeRepo, world: World, tmp_path: Path,
) -> None:
    repo.add(1)
    state = tmp_path / "state"
    _leave_record(world, state, 1)
    stale = _leave_tmp(state, "issue-1-old")
    manager.reap_orphan()
    assert not stale.exists()


def test_a_finished_run_removes_its_tmp(manager: im.Manager, tmp_path: Path) -> None:
    cmd = [sys.executable, "-c", "import os,pathlib;pathlib.Path(os.environ['TMPDIR'],'x').write_text('x')"]
    run = manager._spawn(cmd, tmp_path, "issue-1-done", lambda proc: str(proc.wait(timeout=30)))
    assert run.returncode == 0
    assert not (tmp_path / "state" / "tmp" / "issue-1-done").exists()


def test_the_sweep_spares_the_tmp_a_live_run_uses(tmp_path: Path) -> None:
    mine = _leave_tmp(tmp_path, "issue-2-live")
    old = _leave_tmp(tmp_path, "issue-1-old")
    record = tmp_path / "child.json"
    record.write_text(json.dumps({"name": "issue-2-live"}))
    issue_host.sweep_run_tmp(tmp_path, record, alive=True)
    assert mine.exists()
    assert not old.exists()
