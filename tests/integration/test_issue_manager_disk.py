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


def test_a_full_disk_takes_no_new_issue_and_says_why(
    manager: im.Manager, repo: FakeRepo, world: World, caplog: pytest.LogCaptureFixture,
) -> None:
    issue = repo.add(1)
    taken_over = held_elsewhere(repo, 2, idle=31)
    world.free = issue_host.MIN_FREE_BYTES - 1
    with caplog.at_level("WARNING", logger="issue_manager"):
        assert manager.round() == im.IDLE_SEC
    assert world.runs() == 0
    assert not issue.writes
    assert not taken_over.writes
    assert "남은 디스크 9.9GiB 가 기준 10.0GiB 보다 적어 새 이슈를 맡지 않는다" in caplog.text


def test_enough_disk_takes_the_issue(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    close_on_exit(world, repo.add(1))
    world.free = issue_host.MIN_FREE_BYTES
    manager.round()
    assert world.runs() == 1
