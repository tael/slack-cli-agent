"""The issue manager takes no new issue while the disk is short of room."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import issue_host
import issue_manager as im
from issue_manager_support import (
    FakeRepo,
    World,
    close_on_exit,
    held_elsewhere,
    manager,
    repo,
    world,
)

__all__ = ["manager", "repo", "world"]


GIB = 1024**3


# A disk of 19.5GiB in its normal state has 3.3GiB free; a large one has far more.
@pytest.mark.parametrize(
    "free", [int(3.3 * GIB), 200 * GIB, issue_host.MIN_FREE_BYTES], ids=["small", "large", "limit"],
)
def test_enough_disk_takes_the_issue(manager: im.Manager, repo: FakeRepo, world: World, free: int) -> None:
    close_on_exit(world, repo.add(1))
    world.free = free
    manager.round()
    assert world.runs() == 1


@pytest.mark.parametrize(
    ("free", "shown"), [(GIB, "1.0"), (issue_host.MIN_FREE_BYTES - 1, "1.9")], ids=["short", "just-short"],
)
def test_a_short_disk_takes_no_new_issue_and_says_why(
    manager: im.Manager, repo: FakeRepo, world: World, caplog: pytest.LogCaptureFixture, free: int, shown: str,
) -> None:
    issue = repo.add(1)
    taken_over = held_elsewhere(repo, 2, idle=31)
    world.free = free
    with caplog.at_level("WARNING", logger="issue_manager"):
        assert manager.round() == im.IDLE_SEC
    assert world.runs() == 0
    assert not issue.writes
    assert not taken_over.writes
    assert f"남은 디스크 {shown}GiB 가 기준 2.0GiB 보다 적어 새 이슈를 맡지 않는다" in caplog.text
