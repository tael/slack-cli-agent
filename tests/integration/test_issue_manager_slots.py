"""The daemon loop with several slots: how many issues run at once, and what stops it from taking more."""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import issue_claim
import issue_host
import issue_manager as im
import owner_report
import pytest_workers
from issue_manager_support import DONE, ME, FakeRepo, World, holds, manager, marks, repo, world

from slack_cli_agent.storage.atomic_file import write_text_atomic

__all__ = ["manager", "repo", "world"]

# Each run reports in through one pipe, then waits for its command on another.
SCRIPT = """
number=${TMPDIR##*/issue-}
number=${number%%-*}
echo "$SCA_CONCURRENT_RUNS" > "$FAKE_DIR/up-$number"
eval "$(cat "$FAKE_DIR/go-$number")"
"""
GIB = 1024**3
TOOLS = Path(__file__).resolve().parents[2] / "tools"


class Served:
    """serve() on its own thread, with each issue's run driven from the test."""

    def __init__(self, manager: im.Manager, world: World) -> None:
        self.manager, self.world = manager, world
        self.code: int | None = None
        self.thread = threading.Thread(target=self._serve, daemon=True)
        (world.fake / "hang").write_text(SCRIPT)
        for number in (1, 2, 3):
            os.mkfifo(world.fake / f"up-{number}")
            os.mkfifo(world.fake / f"go-{number}")

    def _serve(self) -> None:
        self.code = self.manager.serve()

    def up(self, number: int) -> str:
        """Blocks until the run of the issue is under way; returns the run count it was told."""
        return (self.world.fake / f"up-{number}").read_text().strip()

    def finish(self, number: int, command: str = ":") -> None:
        (self.world.fake / f"go-{number}").write_text(command)


@pytest.fixture
def serving(manager: im.Manager, world: World) -> Iterator[Callable[..., Served]]:
    pause = threading.Event()

    def wait(proc: subprocess.Popen[bytes], seconds: float) -> None:
        world.procs.append(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=0.02)

    def sleep(seconds: float) -> None:
        # The clock moves faster than real time, slow enough that the runs are not timed out.
        world.now += seconds
        world.slept.append(seconds)
        pause.wait(0.005)

    manager.ports = dataclasses.replace(manager.ports, wait=wait, sleep=sleep)
    started: list[Served] = []

    def start(runs: int = 2) -> Served:
        manager.config = dataclasses.replace(manager.config, runs=runs)
        served = Served(manager, world)
        started.append(served)
        return served

    yield start
    manager.stop()
    for served in started:
        if served.thread.ident:
            served.thread.join(timeout=30)
            assert not served.thread.is_alive()


def test_slots_are_filled_at_once_and_no_further(
    repo: FakeRepo, world: World, serving: Callable[..., Served],
) -> None:
    issues = [repo.add(number) for number in (1, 2, 3)]
    served = serving(2)
    served.thread.start()
    # Neither has ended, so both being up means they run side by side.
    assert [served.up(1), served.up(2)] == ["2", "2"]
    assert not issues[2].writes
    issues[0].state = "closed"
    served.finish(1)
    assert served.up(3) == "2" and holds(issues[1]) == "im-box"
    for number in (2, 3):
        issues[number - 1].state = "closed"
        served.finish(number)


def test_without_the_setting_one_issue_runs_at_a_time(
    repo: FakeRepo, world: World, serving: Callable[..., Served], tmp_path: Path,
) -> None:
    assert im.build_manager(tmp_path / "other", {}).config.runs == 1
    assert im.build_manager(tmp_path / "other", {"SCA_CONCURRENT_RUNS": "3"}).config.runs == 3
    issues = [repo.add(1), repo.add(2)]
    served = serving(1)
    served.thread.start()
    assert served.up(1) == "1" and not issues[1].writes
    issues[0].state = "closed"
    served.finish(1)
    assert served.up(2) == "1"
    issues[1].state = "closed"
    served.finish(2)


def test_one_failed_run_leaves_the_other_and_its_slot_is_refilled(
    repo: FakeRepo, world: World, serving: Callable[..., Served],
) -> None:
    issues = [repo.add(1), repo.add(2), repo.add(3, "needs-host:other")]
    served = serving(2)
    served.thread.start()
    served.up(1)
    served.up(2)
    world.say(DONE)
    served.finish(1, "exit 1")
    # The failed issue is the only one left, so the freed slot takes it again.
    served.up(1)
    assert len(marks(issues[0])) == 1 and holds(issues[1]) == "im-box" and not marks(issues[1])
    for number in (1, 2):
        issues[number - 1].state = "closed"
        served.finish(number)


def silent_report(manager: im.Manager, world: World) -> list[str]:
    stamp = manager.config.state_dir / owner_report.MANAGER_HEARTBEAT.name
    return owner_report.silent_manager(stamp, {}, datetime.fromtimestamp(world.now, UTC))[0]


def pass_the_report_limit(manager: im.Manager, world: World, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Moves the clock past the limit and waits for the daemon to write a new stamp."""
    world.now += owner_report.IDLE_AFTER.total_seconds() + im.STAMP_SEC
    written = threading.Event()

    def observed(path: Path, text: str) -> None:
        write_text_atomic(path, text)
        if path.name == owner_report.MANAGER_HEARTBEAT.name and not silent_report(manager, world):
            written.set()

    monkeypatch.setattr(im, "write_text_atomic", observed)
    written.wait(timeout=5)
    return silent_report(manager, world)


def test_the_report_sees_a_daemon_alive_while_it_runs_and_silent_once_it_stops(
    manager: im.Manager, repo: FakeRepo, world: World, serving: Callable[..., Served],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issues = [repo.add(1), repo.add(2)]
    served = serving(2)
    served.thread.start()
    served.up(1)
    served.up(2)
    # Every slot is taken, for longer than the report waits.
    assert pass_the_report_limit(manager, world, monkeypatch) == []
    served.finish(1, "exit 1")
    served.up(1)
    assert len(marks(issues[0])) == 1
    [ended] = [thread for thread in threading.enumerate() if thread.name == "issue-2"]
    issues[1].state = "closed"
    served.finish(2)
    ended.join(timeout=20)
    # One run failed and the other ended since, and the retaken one is still young enough to pass the limit.
    assert pass_the_report_limit(manager, world, monkeypatch) == []
    manager.stop()
    served.thread.join(timeout=30)
    assert served.code == 0
    world.now += owner_report.IDLE_AFTER.total_seconds() + im.STAMP_SEC
    [line] = silent_report(manager, world)
    assert line.startswith("[멈춤 의심]")


def test_a_moved_checkout_takes_nothing_new_and_ends_after_every_run(
    repo: FakeRepo, world: World, serving: Callable[..., Served],
) -> None:
    issues = [repo.add(1), repo.add(2)]
    served = serving(2)
    served.thread.start()
    served.up(1)
    served.up(2)
    world.head = "bbb"
    later = repo.add(3)
    issues[0].state = "closed"
    served.finish(1)
    served.thread.join(timeout=1)
    assert served.thread.is_alive() and holds(issues[1]) == "im-box"
    issues[1].state = "closed"
    served.finish(2)
    served.thread.join(timeout=30)
    assert served.code == 0 and not later.writes


def test_a_restart_resumes_every_issue_it_held(
    repo: FakeRepo, world: World, serving: Callable[..., Served],
) -> None:
    higher = repo.add(3, "P1")
    held = [repo.add(1), repo.add(2)]
    for issue in held:
        assert issue_claim.run(["claim", str(issue.number), "--lease"], repo, ME) == 0
    served = serving(2)
    served.thread.start()
    served.up(1)
    served.up(2)
    assert not higher.writes
    for issue in held:
        issue.state = "closed"
    higher.state = "closed"
    served.finish(1)
    served.finish(2)


SHORTAGES = [(0, 64 * GIB, "디스크 0.0GiB"), (64 * GIB, GIB, "메모리 1.0GiB")]


@pytest.mark.parametrize(("free", "memory", "logged"), SHORTAGES, ids=["disk", "memory"])
def test_a_shortage_takes_nothing_beside_a_run_and_keeps_it(
    manager: im.Manager, repo: FakeRepo, world: World, caplog: pytest.LogCaptureFixture,
    free: int, memory: int, logged: str,
) -> None:
    first, second = repo.add(1), repo.add(2)
    unit, _ = manager.next_unit()
    assert unit is not None
    world.free = free
    manager.ports = dataclasses.replace(manager.ports, available_memory=lambda: memory)
    with caplog.at_level(logging.WARNING, logger="issue_manager"):
        assert manager.next_unit() == (None, im.IDLE_SEC)
    assert logged in caplog.text and not second.writes and holds(first) == "im-box"


def test_short_memory_does_not_hold_back_the_only_run(manager: im.Manager, repo: FakeRepo) -> None:
    repo.add(1)
    manager.ports = dataclasses.replace(manager.ports, available_memory=lambda: 0)
    unit, _ = manager.next_unit()
    assert unit is not None and unit.number == 1


def test_a_stop_during_a_failed_pick_keeps_the_claims(manager: im.Manager, repo: FakeRepo) -> None:
    issue = repo.add(1)
    unit, _ = manager.next_unit()
    assert unit is not None
    # The run has ended with its claim kept, as a stopped run does.
    manager._running.clear()
    manager.stop()
    repo.down = True
    assert manager.next_unit() == (None, 0)
    repo.down = False
    assert holds(issue) == "im-box"


def test_an_ended_run_does_not_cut_short_a_deferred_pick(
    manager: im.Manager, repo: FakeRepo, world: World, serving: Callable[..., Served],
) -> None:
    issue = repo.add(1)
    served = serving(2)
    deferred = threading.Event()

    def triage(ask: object, stopping: Callable[[], bool]) -> set[int]:
        if not issue.writes:
            return set()
        deferred.set()
        raise im.Deferred("claude 사용 한도", world.now + 10**9)

    world.triage = triage
    served.thread.start()
    served.up(1)
    assert deferred.wait(timeout=20)
    [run] = [thread for thread in threading.enumerate() if thread.name == "issue-1"]
    later = repo.add(2)
    issue.state = "closed"
    served.finish(1)
    run.join(timeout=20)
    # Well past the rest an ended run asks for, then a few turns of the loop.
    world.now += 10 * im.MIN_GAP_SEC
    turns = len(world.slept) + 5
    while len(world.slept) < turns:
        served.thread.join(timeout=0.01)
    assert not later.writes


def test_available_memory_is_read_from_the_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 4000000 kB\nMemAvailable: 2000 kB\n")
    monkeypatch.setattr(sys, "platform", "linux")
    assert issue_host.available_memory(meminfo) == 2000 * 1024
    assert issue_host.available_memory(tmp_path / "none") is None
    monkeypatch.setattr(sys, "platform", "darwin")
    reply = subprocess.CompletedProcess([], 0, stdout="1000\n25\n")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: reply)
    assert issue_host.available_memory() == 250


def test_an_installed_count_runs_that_many_issues_within_the_single_run_test_budget(
    manager: im.Manager, repo: FakeRepo, world: World, serving: Callable[..., Served],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    printed = subprocess.run(
        ["/bin/bash", str(TOOLS / "register-issue-manager.sh"), "--print"], capture_output=True, text=True,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "SCA_HOST_ALIAS": "t1", "SCA_CONCURRENT_RUNS": "3"},
        check=True, timeout=60,
    ).stdout
    prefix = "Environment=SCA_CONCURRENT_RUNS="
    installed = [line.removeprefix(prefix) for line in printed.splitlines() if line.startswith(prefix)]
    assert installed == ["3"]
    runs = int(installed[0])
    issues = [repo.add(number) for number in (1, 2, 3)]
    served = serving(runs)
    served.thread.start()
    # All three are up at once, none ended, so the install count is what runs side by side.
    assert [served.up(number) for number in (1, 2, 3)] == ["3", "3", "3"]
    assert all(holds(issue) == "im-box" for issue in issues)
    for number in (1, 2, 3):
        issues[number - 1].state = "closed"
        # The run reports its worker count through the pipe it came up on.
        served.finish(number, f'echo "$(python3 "{TOOLS}/pytest_workers.py")" > "$FAKE_DIR/up-{number}"')
    counts = [int(served.up(number)) for number in (1, 2, 3)]
    manager.stop()
    served.thread.join(timeout=30)
    total = sum(counts)
    alone = pytest_workers.worker_count(os.cpu_count() or 1, pytest_workers.total_memory_mb())
    assert total <= max(alone, runs)
    assert served.code == 0
