"""A run that has answered but not ended, a long call before the answer, and waiting on another issue."""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import issue_linger
import issue_manager as im
from issue_manager_support import (
    FakeRepo,
    World,
    close_on_exit,
    holds,
    manager,
    marks,
    repo,
    world,
)

__all__ = ["manager", "repo", "world"]


def test_a_child_left_after_the_final_answer_ends_the_run_without_a_failure(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    issue = repo.add(1)
    printed = world.fake / "printed"
    (world.fake / "hang").write_text(f'cat "$FAKE_DIR/stdout"\ntouch "{printed}"\nexec sleep 100\n')

    def until_printed() -> None:
        for _ in range(1_000_000):
            if printed.exists():
                return
            os.sched_yield()

    world.on_wait = until_printed
    started = world.now
    manager.round()
    assert issue_linger.AFTER_ANSWER_SEC <= world.now - started < im.RUN_CAP_SEC
    assert world.procs[-1].poll() is not None
    assert not marks(issue) and holds(issue) == ""


def test_a_long_call_before_the_answer_is_not_ended(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    issue = repo.add(1)
    (world.fake / "hang").write_text("exec sleep 100\n")
    polls: list[int] = []

    def tick() -> None:
        polls.append(1)
        if len(polls) == 4 * issue_linger.AFTER_ANSWER_SEC // im.POLL_SEC:
            assert world.procs[-1].poll() is None
            os.killpg(world.procs[-1].pid, signal.SIGKILL)

    world.on_wait = tick
    manager.round()
    assert len(polls) >= 4 * issue_linger.AFTER_ANSWER_SEC // im.POLL_SEC
    assert len(marks(issue)) == 1


def say_wait(world: World, issue: object, target: int) -> None:
    def comment() -> None:
        issue.say(f"<!-- sca-wait-issue: #{target} -->\n#{target} 의 결과를 기다린다")  # type: ignore[attr-defined]

    world.on_exit = comment


def test_waiting_on_another_issue_is_no_failure_and_resumes_after_it_closes(
    manager: im.Manager, repo: FakeRepo, world: World,
) -> None:
    first = repo.add(1, "P1")
    other = repo.add(2, "P2")
    say_wait(world, first, 2)
    manager.round()
    assert not marks(first) and holds(first) == ""
    close_on_exit(world, other)
    manager.round()
    assert [n for n, _ in world.workspaces] == [1, 2]
    close_on_exit(world, first)
    manager.round()
    assert [n for n, _ in world.workspaces] == [1, 2, 1]


def test_issues_that_wait_on_each_other_are_not_a_wait(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    first = repo.add(1, "P1")
    other = repo.add(2, "P2")
    other.say("<!-- sca-wait-issue: #1 -->\n기다린다")
    say_wait(world, first, 2)
    manager.round()
    assert len(marks(first)) == 1
