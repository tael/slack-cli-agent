"""PreToolUse install_guard: an install needs an installed-check first."""

from __future__ import annotations

from pathlib import Path

from hook_support import run_hook

from slack_cli_agent.guard.pretool import install_guard


class TestInstallGuard:
    def _env(self, tmp_path: Path) -> dict[str, str]:
        return {
            "INSTALL_GUARD_MARK_DIR": str(tmp_path / "mark"),
            "INSTALL_GUARD_RESULT_DIR": str(tmp_path / "result"),
        }

    def test_미확인_설치명령은_거부한다(self, tmp_path: Path) -> None:
        payload = {
            "tool_name": "Bash",
            "session_id": "sess-1",
            "tool_input": {"command": "brew install ghidra"},
        }
        result, proc = run_hook(install_guard.HOOK_SCRIPT, payload, self._env(tmp_path))
        assert proc.returncode == 0
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_확인_이력이_있으면_통과한다(self, tmp_path: Path) -> None:
        env = self._env(tmp_path)
        check_payload = {
            "tool_name": "Bash",
            "session_id": "sess-2",
            "tool_input": {"command": "installed-check ghidra"},
        }
        checked, proc1 = run_hook(install_guard.HOOK_SCRIPT, check_payload, env)
        assert proc1.returncode == 0
        assert checked is None

        install_payload = {
            "tool_name": "Bash",
            "session_id": "sess-2",
            "tool_input": {"command": "brew install ghidra"},
        }
        result, proc2 = run_hook(install_guard.HOOK_SCRIPT, install_payload, env)
        assert proc2.returncode == 0
        assert result is None

    def test_설치_명령이_아니면_통과한다(self, tmp_path: Path) -> None:
        payload = {
            "tool_name": "Bash",
            "session_id": "sess-3",
            "tool_input": {"command": "ls -la"},
        }
        result, proc = run_hook(install_guard.HOOK_SCRIPT, payload, self._env(tmp_path))
        assert proc.returncode == 0
        assert result is None
