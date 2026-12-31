"""glob_nomatch_guard against a real zsh: the rewritten command runs where the original aborts."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from slack_cli_agent.guard import hookkit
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


class TestCommandInVariable:
    COMMAND = 'B="printf [%s]"; X="p q"; $B a "$X"'

    def _rewritten(self) -> str:
        result = guard.check(hookkit.Call({"tool_name": "Bash", "tool_input": {"command": self.COMMAND}}))
        assert result is not None and result.updated_input is not None
        return str(result.updated_input["command"])

    @pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh is not installed")
    def test_zsh_fails_before_the_fix(self, tmp_path: Path) -> None:
        assert _run("zsh", self.COMMAND, tmp_path).returncode == 127

    @pytest.mark.parametrize("shell", ["zsh", "bash"])
    def test_runs_after_the_fix_and_keeps_quoted_words(self, shell: str, tmp_path: Path) -> None:
        if shutil.which(shell) is None:
            pytest.skip(f"{shell} is not installed")
        proc = _run(shell, self._rewritten(), tmp_path)
        assert (proc.returncode, proc.stdout) == (0, "[a][p q]")


def _guarded(command: str) -> str:
    result = guard.check(hookkit.Call({"tool_name": "Bash", "tool_input": {"command": command}}))
    if result is None or result.updated_input is None:
        return command
    return str(result.updated_input["command"])


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh is not installed")
class TestFunctionNamedLikeAlias:
    @staticmethod
    def _eval(command: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        # The engine sources the user's aliases and then evals the whole command string.
        script = f"alias g=git; alias get=false; eval {shlex.quote(command)}"
        return _run("zsh", script, cwd)

    @pytest.mark.parametrize("command", [
        "g(){ echo \"got $1\"; }\ng 'a b'",
        "mkdir -p d; cd d; g () { echo \"got $1\"; }; g 'a b'",
        "function get { echo \"got $1\"; }; get 'a b'",
    ])
    def test_definition_runs_after_the_fix(self, tmp_path: Path, command: str) -> None:
        assert self._eval(command, tmp_path).stdout != "got a b\n"
        proc = self._eval(_guarded(command), tmp_path)
        assert proc.stderr == ""
        assert proc.stdout == "got a b\n"
        assert proc.returncode == 0

    def test_exit_status_and_glob_fix_survive(self, tmp_path: Path) -> None:
        proc = self._eval(_guarded("g(){ ls *.none; }; g; exit 7"), tmp_path)
        assert "no matches found" not in proc.stderr
        assert proc.returncode == 7

    def test_wrapped_command_runs_in_bash(self, tmp_path: Path) -> None:
        proc = _run("bash", _guarded("g(){ echo ok; }; g"), tmp_path)
        assert proc.stdout == "ok\n"
        assert proc.stderr == ""


@pytest.mark.parametrize("shell", ["zsh", "bash"])
class TestOpenStdin:
    COMMAND = "cat > /dev/null; cat <<'E'\n1 <= 2\nE\nprintf piped | cat"

    @staticmethod
    def _run_with_open_stdin(shell: str, command: str, timeout: float) -> str:
        if shutil.which(shell) is None:
            pytest.skip(f"{shell} is not installed")
        # The write end stays open and silent, like the stdin the engine leaves the command.
        read_end, write_end = os.pipe()
        try:
            return subprocess.run([shell, "-c", f"eval {shlex.quote(command)}"], stdin=read_end,
                                  capture_output=True, text=True, check=True, timeout=timeout).stdout
        finally:
            os.close(read_end)
            os.close(write_end)

    def test_hangs_before_the_fix(self, shell: str) -> None:
        with pytest.raises(subprocess.TimeoutExpired):
            self._run_with_open_stdin(shell, self.COMMAND, 0.5)

    def test_ends_after_the_fix_and_keeps_heredoc_and_pipe_input(self, shell: str) -> None:
        assert self._run_with_open_stdin(shell, _guarded(self.COMMAND), 30) == "1 <= 2\npiped"
