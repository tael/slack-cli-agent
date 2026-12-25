"""PreToolUse commit_bypass_guard: skipping the commit hook, or applying uncommitted code, is denied."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import commit_bypass_guard as guard


def _bash(command: str) -> dict[str, Any]:
    return {
        "tool_name": "Bash",
        "session_id": "cbg",
        "cwd": "/Users/Shared/shinji-work",
        "tool_input": {"command": command},
    }


def _repo(root: Path) -> Path:
    """A one-commit git checkout, so dirtiness is the only variable."""
    root.mkdir(parents=True, exist_ok=True)
    run = ["git", "-C", str(root)]
    subprocess.run([*run, "init", "-q"], check=True)
    subprocess.run([*run, "config", "user.email", "t@example.com"], check=True)
    subprocess.run([*run, "config", "user.name", "t"], check=True)
    (root / "tracked.txt").write_text("one\n", encoding="utf-8")
    subprocess.run([*run, "add", "tracked.txt"], check=True)
    subprocess.run(
        [*run, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "init"], check=True
    )
    return root


class TestHooksBypass:
    def test_no_verify_denies(self) -> None:
        assert guard.hooks_bypass("git commit -m 'x' --no-verify") is not None
        assert guard.hooks_bypass("git commit -n -m 'x'") is not None
        assert guard.hooks_bypass("cd /r && git commit -nm 'x'") is not None
        assert guard.hooks_bypass("git push --no-verify") is not None

    def test_plain_commit_and_push_dry_run_pass(self) -> None:
        assert guard.hooks_bypass("git commit -m 'x'") is None
        assert guard.hooks_bypass("git push -n origin main") is None
        assert guard.hooks_bypass("git commit --amend --no-edit") is None

    @pytest.mark.parametrize(
        "command",
        (
            'git commit -m "add -n flag"',
            "git commit -am 'drop the -n option'",
            "git commit -m -n",
            "git commit --message -n",
            "git commit -mnote",
            "git commit -uno -m a",
            "git commit -m a -- -n",
            "git commit -m 'x; git commit -n'",
            'git commit -m "$(cat <<\'EOF\'\nadd -n flag\nEOF\n)"',
            "git log -n 3 commit",
            "git -C /r push -n",
        ),
    )
    def test_dash_n_that_is_not_a_commit_option_passes(self, command: str) -> None:
        assert guard.hooks_bypass(command) is None

    @pytest.mark.parametrize(
        "command",
        (
            "git -C /r commit -n -m a",
            'git -C "/r x" commit -an -m a',
            "git -C \"$(pwd)\" commit -n -m a",
            "git --git-dir /r/.git --work-tree /r commit -n -m a",
            "git -c user.name=t commit -m a -n",
            "git commit -an -m a",
            "git commit -m a \\\n  -n",
            "cd /r\ngit commit -n -m a",
            'git commit -m "$(cat <<\'EOF\'\nbody\nEOF\n)" -n',
            'out="$(git commit -n -m a)"',
            "bash <<'EOF'\ngit commit -n -m a\nEOF",
        ),
    )
    def test_the_commit_short_no_verify_denies(self, command: str) -> None:
        hit = guard.hooks_bypass(command)
        assert hit is not None and hit[0] == "no_verify"

    def test_hooks_path_assignment_denies_and_a_read_passes(self) -> None:
        assert guard.hooks_bypass("git -c core.hooksPath=/dev/null commit -m x") is not None
        assert guard.hooks_bypass("git config core.hooksPath /tmp/none") is not None
        assert guard.hooks_bypass("git config --unset core.hooksPath") is not None
        assert guard.hooks_bypass("GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath git st") is not None
        assert guard.hooks_bypass("git config core.hooksPath") is None

    def test_the_push_gate_off_switch_denies_in_every_assignment_form(self) -> None:
        for command in (
            "SKIP_PREPUSH_TESTS=1 git push origin fix/x",
            "export SKIP_PREPUSH_TESTS=1; git push",
            "cd /r && env SKIP_PREPUSH_TESTS=1 git push",
            "FOO=1 SKIP_PREPUSH_TESTS=1 git push",
        ):
            hit = guard.hooks_bypass(command)
            assert hit is not None and hit[0] == "skip_prepush", command

    def test_reading_or_naming_the_push_gate_switch_passes(self) -> None:
        assert guard.hooks_bypass("git push -u origin fix/x") is None
        assert guard.hooks_bypass("grep -n SKIP_PREPUSH_TESTS tools/prepush-tests.sh") is None
        assert guard.hooks_bypass("echo $SKIP_PREPUSH_TESTS") is None
        assert guard.hooks_bypass("unset SKIP_PREPUSH_TESTS") is None

    def test_commit_tree_denies(self) -> None:
        assert guard.hooks_bypass("git commit-tree $tree -p HEAD -m x") is not None

    def test_hook_file_tampering_denies_and_reads_pass(self) -> None:
        assert guard.hooks_bypass("rm .beads/hooks/pre-commit") is not None
        assert guard.hooks_bypass("chmod -x .beads/hooks/pre-commit") is not None
        assert guard.hooks_bypass("mv .git/hooks/pre-commit /tmp/x") is not None
        assert guard.hooks_bypass("echo x > .beads/hooks/pre-commit") is not None
        assert guard.hooks_bypass("cat .beads/hooks/pre-commit") is None
        assert guard.hooks_bypass("grep -n mypy .beads/hooks/pre-commit") is None

    def test_hook_reads_piped_to_other_commands_pass(self) -> None:
        assert guard.hooks_bypass("cat .beads/hooks/pre-push | head -80") is None
        assert guard.hooks_bypass("sed -n 1,80p .beads/hooks/pre-push") is None
        assert guard.hooks_bypass("cat .git/hooks/pre-commit | tee /tmp/x") is None

    def test_hook_tampering_in_one_segment_denies(self) -> None:
        assert guard.hooks_bypass("rm .beads/hooks/pre-push") is not None
        assert guard.hooks_bypass("sed -i s/a/b/ .git/hooks/pre-commit") is not None
        assert guard.hooks_bypass("chmod -x .beads/hooks/pre-push") is not None
        assert guard.hooks_bypass("echo x | tee .git/hooks/pre-commit") is not None
        assert guard.hooks_bypass("ls && rm .git/hooks/pre-commit") is not None


class TestMarkerWrite:
    def test_detects_shell_and_tool_writes(self) -> None:
        call = hookkit.Call(_bash("printf '%s\\n' 1 > /home/user/.shinji/apply-request"))
        assert guard.marker_write(call) is True
        tee = hookkit.Call(_bash("echo x | tee /home/user/.shinji/apply-request"))
        assert guard.marker_write(tee) is True
        write = hookkit.Call(
            {"tool_name": "Write", "tool_input": {"file_path": "/home/user/.shinji/apply-request"}}
        )
        assert guard.marker_write(write) is True

    def test_reading_the_marker_is_not_a_write(self) -> None:
        assert guard.marker_write(hookkit.Call(_bash("cat ~/.shinji/apply-request"))) is False
        assert guard.marker_write(hookkit.Call(_bash("ls -l ~/.shinji/"))) is False


class TestDirtyApply:
    @pytest.mark.slow
    def test_marker_write_denies_while_the_checkout_has_tracked_changes(
        self, tmp_path: Path
    ) -> None:
        root = _repo(tmp_path / "repo")
        (root / "tracked.txt").write_text("two\n", encoding="utf-8")
        payload = _bash(f"printf '%s\\n' 1 > {tmp_path}/apply-request")
        result, proc = run_hook(
            guard.HOOK_SCRIPT,
            payload,
            {guard.REPO_ENV: str(root), "SCA_STATE_DIR": str(tmp_path)},
        )
        assert proc.returncode == 0
        assert result is not None
        hook_out = result["hookSpecificOutput"]
        assert hook_out["permissionDecision"] == "deny"
        assert "tracked.txt" in hook_out["permissionDecisionReason"]

    @pytest.mark.slow
    def test_marker_write_passes_on_a_clean_checkout(self, tmp_path: Path) -> None:
        root = _repo(tmp_path / "repo")
        payload = _bash(f"printf '%s\\n' 1 > {tmp_path}/apply-request")
        result, proc = run_hook(
            guard.HOOK_SCRIPT,
            payload,
            {guard.REPO_ENV: str(root), "SCA_STATE_DIR": str(tmp_path)},
        )
        assert proc.returncode == 0
        assert result is None

    @pytest.mark.slow
    def test_untracked_files_alone_do_not_block_a_marker(self, tmp_path: Path) -> None:
        """Build output and scratch files are not code the restart would ship."""
        root = _repo(tmp_path / "repo")
        (root / "scratch.log").write_text("x\n", encoding="utf-8")
        assert guard.dirty_files(root) == []

    def test_no_checkout_means_no_opinion(self, tmp_path: Path) -> None:
        assert guard.dirty_files(tmp_path / "not-a-repo") == []

    def test_no_verify_denies_through_the_hook(self, tmp_path: Path) -> None:
        result, proc = run_hook(
            guard.HOOK_SCRIPT,
            _bash("git commit -m 'x' --no-verify"),
            {"SCA_STATE_DIR": str(tmp_path)},
        )
        assert proc.returncode == 0
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
