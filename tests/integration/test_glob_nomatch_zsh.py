"""glob_nomatch_guard against a real zsh: the rewritten command runs where the original aborts."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from slack_cli_agent.guard.pretool import glob_nomatch_guard as guard


def _run(shell: str, command: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([shell, "-c", command], cwd=cwd, capture_output=True, text=True, check=False, timeout=30)


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh is not installed")
class TestZshBehavior:
    COMMAND = "grep -rl needle --include=*.yaml . ; echo reached"

    def test_unmatched_glob_aborts_before_the_fix(self, tmp_path: Path) -> None:
        (tmp_path / "a.txt").write_text("needle")
        proc = _run("zsh", self.COMMAND, tmp_path)
        assert "no matches found" in proc.stderr
        assert "needle" not in proc.stdout

    def test_unmatched_glob_runs_the_command_after_the_fix(self, tmp_path: Path) -> None:
        (tmp_path / "a.txt").write_text("needle")
        proc = _run("zsh", guard.PREFIX + self.COMMAND, tmp_path)
        assert "no matches found" not in proc.stderr
        assert proc.returncode == 0
        assert "reached" in proc.stdout

    def test_matching_glob_still_expands(self, tmp_path: Path) -> None:
        (tmp_path / "a.yaml").write_text("x")
        proc = _run("zsh", guard.PREFIX + "ls *.yaml", tmp_path)
        assert proc.stdout.strip() == "a.yaml"
        assert proc.returncode == 0

    def test_prefix_is_harmless_in_bash(self, tmp_path: Path) -> None:
        proc = _run("bash", guard.PREFIX + "echo ok", tmp_path)
        assert proc.returncode == 0
        assert proc.stdout.strip() == "ok"
        assert proc.stderr == ""
