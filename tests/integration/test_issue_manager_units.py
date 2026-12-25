"""Two run units of one manager side by side: what ends one leaves the other running."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import subprocess
import sys
import threading
from collections import defaultdict
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import issue_host
import issue_manager as im
from issue_manager_support import DONE, FakeRepo, Issue, World, holds, manager, marks, repo, world
from issue_ports import Unit

__all__ = ["manager", "repo", "world"]

# The run's TMPDIR carries its issue number. Each run reports in, then waits for its own command. Both files are
# pipes, so each side blocks until the other is there.
SCRIPT = """
number=${TMPDIR##*/issue-}
number=${number%%-*}
echo "$SCA_HOST_ALIAS $SCA_CLAIM_SESSION_ID" > "$FAKE_DIR/up-$number"
eval "$(cat "$FAKE_DIR/go-$number")"
"""
LIMIT_REPLY = json.dumps({"type": "result", "is_error": True, "result": "Claude AI usage limit reached|9999999999"})


class Running:
    """One unit on its own thread, against a clock only the test moves."""

    def __init__(self, manager: im.Manager, world: World, unit: Unit, watched: threading.Event) -> None:
        self.manager, self.world, self.number = manager, world, unit.number
        name = f"run-{unit.number}"
        self.thread = threading.Thread(target=manager.run_unit, args=(unit,), name=name, daemon=True)
        self.thread.start()
        self.seen = (world.fake / f"up-{self.number}").read_text().strip()
        # The run record and the renewal timers exist once the manager watches the child.
        assert watched.wait(timeout=20)

    def finish(self, command: str = ":") -> None:
        (self.world.fake / f"go-{self.number}").write_text(command)
        self.join()

    def join(self) -> None:
        self.thread.join(timeout=30)
        assert not self.thread.is_alive()


@pytest.fixture
def units(manager: im.Manager, world: World) -> Iterator[Callable[[], Running]]:
    (world.fake / "hang").write_text(SCRIPT)
    for number in (1, 2):
        os.mkfifo(world.fake / f"up-{number}")
        os.mkfifo(world.fake / f"go-{number}")

    watched: defaultdict[str, threading.Event] = defaultdict(threading.Event)

    def wait(proc: subprocess.Popen[bytes], seconds: float) -> None:
        world.procs.append(proc)
        watched[threading.current_thread().name].set()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=0.02)

    manager.ports = dataclasses.replace(manager.ports, wait=wait)
    started: list[Running] = []

    def start() -> Running:
        unit, _ = manager.next_unit()
        assert unit is not None
        started.append(Running(manager, world, unit, watched[f"run-{unit.number}"]))
        return started[-1]

    yield start
    manager.stop()
    for run in started:
        run.join()


def _records(manager: im.Manager) -> list[int]:
    return sorted(json.loads(p.read_text())["issue"] for p in (manager.config.state_dir / "children").glob("*.json"))


def _finish_well(run: Running, issue: Issue) -> None:
    """The other run is still up and ends as a success on its own."""
    assert run.thread.is_alive() and holds(issue) == "im-box" and _records(run.manager) == [run.number]
    assert [p.name.startswith(f"issue-{run.number}-") for p in (run.manager.config.state_dir / "tmp").iterdir()] == [
        True,
    ]
    issue.state = "closed"
    run.finish()
    assert holds(issue) == "" and not marks(issue) and not _records(run.manager)


@pytest.mark.parametrize(
    ("command", "noted"),
    [
        ("exit 1", "실행 오류"),
        (f"echo '{LIMIT_REPLY}'; exit 1", ""),
    ],
    ids=["failure", "deferral"],
)
def test_one_run_ending_badly_leaves_the_other(
    repo: FakeRepo, world: World, units: Callable[[], Running], command: str, noted: str,
) -> None:
    bad, good = repo.add(1), repo.add(2)
    world.say(DONE)
    first, second = units(), units()
    assert (first.number, second.number) == (1, 2)
    first.finish(command)
    assert holds(bad) == ""
    assert [noted in mark for mark in marks(bad)] == ([True] if noted else [])
    _finish_well(second, good)


def test_a_timeout_ends_only_the_run_that_reached_it(
    repo: FakeRepo, world: World, units: Callable[[], Running],
) -> None:
    slow, young = repo.add(1), repo.add(2)
    first = units()
    world.now += im.RUN_CAP_SEC - 60
    second = units()
    world.now += 61
    first.join()
    assert holds(slow) == "" and "시간 초과" in marks(slow)[0]
    _finish_well(second, young)


def test_a_claim_that_moves_ends_only_its_own_run(
    repo: FakeRepo, world: World, units: Callable[[], Running],
) -> None:
    moved, kept = repo.add(1), repo.add(2)
    first, second = units(), units()
    moved.say("<!-- sca-release: im-box -->")
    moved.say("<!-- sca-claim: im-other -->")
    renewed = threading.Event()

    def seen_renewal(cmd: list[str]) -> bool:
        if "PATCH" in cmd and any(f"/issues/comments/{kept.number}0" in part for part in cmd):
            renewed.set()
        return False

    repo.fail = seen_renewal
    world.now += im.RENEW_SEC + 1
    first.join()
    assert holds(moved) == "im-other" and not marks(moved)
    assert renewed.wait(timeout=20)
    _finish_well(second, kept)


def test_every_unit_of_a_host_counts_as_that_host(
    manager: im.Manager, repo: FakeRepo, units: Callable[[], Running],
) -> None:
    issues = [repo.add(1, "needs-host:box"), repo.add(2, "needs-host:box")]
    other = repo.add(3, "needs-host:other")
    runs = [units(), units()]
    assert [run.seen for run in runs] == ["box im-box", "box im-box"]
    assert all("host:box" in issue.labels for issue in issues)
    assert manager.next_unit() == (None, im.IDLE_SEC) and not other.writes
    for run, issue in zip(runs, issues, strict=True):
        issue.state = "closed"
        run.finish()


def test_a_round_beside_a_run_keeps_its_worktree(
    manager: im.Manager, repo: FakeRepo, units: Callable[[], Running],
) -> None:
    swept: list[set[int]] = []
    manager.ports = dataclasses.replace(manager.ports, sweep=swept.append)
    issue = repo.add(1)
    run = units()
    issue.state = "closed"
    assert manager.next_unit() == (None, im.IDLE_SEC)
    assert 1 in swept[-1]
    run.finish()


def test_restart_ends_and_counts_every_run_left_behind(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issues = [repo.add(1), repo.add(2)]
    children = manager.config.state_dir / "children"
    children.mkdir(parents=True)
    for number in (1, 2):
        proc = subprocess.Popen(["sleep", "100"], start_new_session=True)
        world.procs.append(proc)
        record = {"pgid": proc.pid, "started": issue_host.start_time(proc.pid), "issue": number}
        (children / f"issue-{number}-x.json").write_text(json.dumps(record))
    manager._count_crash(manager.reap_orphan())
    assert [proc.wait(timeout=10) < 0 for proc in world.procs] == [True, True]
    assert [len(marks(issue)) for issue in issues] == [1, 1] and not list(children.iterdir())
