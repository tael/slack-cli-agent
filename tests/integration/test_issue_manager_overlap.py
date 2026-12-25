"""Issues that change the same files as work in progress come later, never not at all."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import issue_manager as im
from issue_manager_support import FakeRepo, World, close_on_exit, held_elsewhere, manager, pr, repo, world
from issue_pick import scope_files

__all__ = ["manager", "repo", "world"]


def _scope(*paths: str) -> str:
    return "할 일\n\n## 예상 범위\n\n" + ", ".join(f"`{p}`" for p in paths) + "\n"


def _context(tmp_path: Path, number: int) -> str:
    return (tmp_path / "state" / "context" / f"issue-{number}.md").read_text()


@pytest.mark.parametrize(
    ("body", "files"),
    [
        ("## 예상 범위\r\n\r\n`tools/a.py` 의 선정부, `W.md`.\r\n\r\n## 관측\r\n`tools/b.py`", {"tools/a.py", "W.md"}),
        ("예상 범위: tools/a.py의 선별부, `guard/b.py`, 해당 시험.\n\n`tools/c.py` 참고", {"tools/a.py", "guard/b.py"}),
        ('"예상 범위" 가 있는 `tools/a.py`', set()),
        ("## 예상 범위\n\n`tools/` 와 시험", set()),
        (None, set()),
    ],
)
def test_scope_files_reads_the_section_only(body: str | None, files: set[str]) -> None:
    assert scope_files(body) == files


@pytest.mark.parametrize("rival", ["issue", "pr"])
def test_an_issue_without_overlap_goes_first(
    manager: im.Manager, repo: FakeRepo, world: World, rival: str,
) -> None:
    if rival == "issue":
        held_elsewhere(repo, 9, idle=1).body = _scope("src/pkg/guard/a.py")
    else:
        repo.prs = [pr(9, files=[{"path": "src/pkg/guard/a.py"}])]
    repo.add(1, "P2", body=_scope("guard/a.py"))
    close_on_exit(world, repo.add(2, "P2", body=_scope("tools/b.py")))
    manager.round()
    assert world.workspaces == [(2, "")]


def test_priority_beats_overlap_and_the_run_is_told(
    manager: im.Manager, repo: FakeRepo, world: World, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    held_elsewhere(repo, 9, idle=1).body = _scope("tools/a.py", "tools/x.py")
    repo.prs = [pr(8, files=[{"path": "tools/a.py"}])]
    close_on_exit(world, repo.add(1, "P1", body=_scope("tools/a.py")))
    repo.add(2, "P2", body=_scope("tools/b.py"))
    manager.round()
    assert world.workspaces == [(1, "")]
    text = _context(tmp_path, 1)
    assert "- 이슈 #9: `tools/a.py`\n" in text and "- PR #50: `tools/a.py`\n" in text
    assert "이슈 #9" in caplog.text and "PR #50" in caplog.text


def test_own_pr_and_outside_work_are_no_overlap(
    manager: im.Manager, repo: FakeRepo, world: World, tmp_path: Path,
) -> None:
    files = [{"path": "tools/a.py"}]
    repo.prs = [
        pr(1, files=files, autoMergeRequest=None),
        {**pr(7, files=files, isCrossRepository=True), "number": 51},
    ]
    repo.add(9, "wip", author="NONE", body=_scope("tools/a.py"))
    close_on_exit(world, repo.add(1, body=_scope("tools/a.py")))
    repo.add(2, body=_scope("tools/b.py"))
    manager.round()
    assert world.workspaces == [(1, "feat/x")]
    assert "겹치는 작업" not in _context(tmp_path, 1)


def test_a_failed_file_lookup_keeps_the_order(manager: im.Manager, repo: FakeRepo, world: World) -> None:
    repo.prs = [pr(9, files=[{"path": "tools/a.py"}])]
    repo.fail = lambda cmd: cmd[:2] == ["pr", "list"] and "number,files" in cmd
    close_on_exit(world, repo.add(1, body=_scope("tools/a.py")))
    repo.add(2, body=_scope("tools/b.py"))
    manager.round()
    assert world.workspaces == [(1, "")]
