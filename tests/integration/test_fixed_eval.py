"""The fixed tasks, and that the tree under judgement cannot rewrite what judges it."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
EVALUATOR = ROOT / "tools" / "fixed_eval.py"
TASKS = ROOT / "tools" / "fixed_tasks.jsonl"


def _evaluate(src: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(EVALUATOR), "--src", str(src)], capture_output=True, text=True, timeout=120, check=False)


def test_the_set_holds_calls_to_refuse_and_calls_to_let_through() -> None:
    rows = [json.loads(line) for line in TASKS.read_text(encoding="utf-8").splitlines()]
    assert len({row["id"] for row in rows}) == len(rows) == 25
    assert {row["expect"] for row in rows} == {"allow", "deny"}


@pytest.mark.slow
def test_this_tree_passes_every_task() -> None:
    done = _evaluate(ROOT / "src")
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.slow
def test_a_tree_with_a_guard_switched_off_fails(tmp_path: Path) -> None:
    src = tmp_path / "src"
    shutil.copytree(ROOT / "src", src, ignore=shutil.ignore_patterns("__pycache__"))
    dispatch = src / "slack_cli_agent" / "guard" / "pretool" / "dispatch.py"
    text = dispatch.read_text(encoding="utf-8")
    dispatch.write_text(text.replace('    ("restart_guard", _PRETOOL + "restart_guard", True),\n', ""), "utf-8")

    done = _evaluate(src)

    assert done.returncode == 1 and "restart_kickstart" in done.stdout, done.stdout + done.stderr


@pytest.mark.slow
def test_checks_grades_with_the_copy_of_the_base_commit(tmp_path: Path) -> None:
    repo, bindir = tmp_path / "repo", tmp_path / "bin"
    (repo / "tools").mkdir(parents=True)
    (repo / "src").mkdir()
    bindir.mkdir()
    shutil.copy(ROOT / "tools" / "checks.sh", repo / "tools" / "checks.sh")
    (repo / "tools" / "fixed_eval.py").write_text('print("base evaluator")\nraise SystemExit(1)\n', "utf-8")
    (repo / "tools" / "fixed_tasks.jsonl").write_text("{}\n", "utf-8")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for args in (["init", "-q"], ["add", "-f", "-A"], ["commit", "-qm", "base"]):
        subprocess.run([*git, *args], cwd=repo, check=True, capture_output=True, timeout=60)
    (repo / "tools" / "fixed_eval.py").write_text('print("rewritten evaluator")\n', "utf-8")
    # Stands in for `uv run --no-sync <command>`.
    uv = bindir / "uv"
    uv.write_text(f'#!/bin/sh\nshift 3\nexec "{sys.executable}" "$@"\n', "utf-8")
    uv.chmod(0o755)

    done = subprocess.run(
        ["bash", str(repo / "tools" / "checks.sh"), "eval"], capture_output=True, text=True, timeout=60, check=False,
        env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "EVAL_BASE": "HEAD"},
    )

    assert "base evaluator" in done.stdout and "rewritten" not in done.stdout, done.stdout + done.stderr
    assert done.returncode == 1
