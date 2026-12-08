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

    def _decision(self, tmp_path: Path, command: str) -> str | None:
        payload = {"tool_name": "Bash", "session_id": "sess-q", "tool_input": {"command": command}}
        result, proc = run_hook(install_guard.HOOK_SCRIPT, payload, self._env(tmp_path))
        assert proc.returncode == 0
        return None if result is None else str(result["hookSpecificOutput"]["permissionDecision"])

    def test_인용문과_heredoc_속_설치_문구는_통과한다(self, tmp_path: Path) -> None:
        for command in (
            'grep -n "pip install|uv pip" x.py',
            "rg 'brew install' docs",
            "cat > /tmp/n.md <<'EOF'\npip install foo\nbrew install bar\nEOF",
            'git commit -m "docs: pip install 안내"',
        ):
            assert self._decision(tmp_path, command) is None, command

    def test_셸로_감싼_실제_설치는_계속_거부한다(self, tmp_path: Path) -> None:
        for command in (
            'bash -c "pip install requests"',
            "sh -lc 'brew install ghidra'",
            "eval 'npm i -g foo'",
            "grep x f && pip install requests",
            "echo \"$(pip install requests)\"",
            "bash <<EOF\nbrew install ghidra\nEOF",
            'curl -L "https://github.com/a/b/releases/download/v1/x.dmg" -o x.dmg',
        ):
            assert self._decision(tmp_path, command) == "deny", command

    def test_가상환경_안_설치는_통과한다(self, tmp_path: Path) -> None:
        for command in (
            # 오탐 사례: venv 에 matplotlib 를 넣는 명령이 막혔다
            (
                "(uv pip install --python .venv-cad/bin/python matplotlib 2>&1 "
                "|| .venv-cad/bin/python -m pip install -q matplotlib 2>&1) | tail -3"
            ),
            "cd /Users/Shared/aoi-work; .venv-cad/bin/python -m pip install -q matplotlib pymupdf",
            ".venv/bin/pip install requests",
            "/Users/x/proj/.venv/bin/pip3 install requests",
            "venv/bin/python3.12 -m pip install requests",
            "uv pip install --python=/Users/x/proj/.venv/bin/python requests",
            "pip install -r requirements.txt",
        ):
            assert self._decision(tmp_path, command) is None, command

    def test_가상환경_밖_설치는_계속_거부한다(self, tmp_path: Path) -> None:
        for command in (
            "pip install requests",
            "python3 -m pip install requests",
            "uv pip install --python /usr/bin/python3 requests",
            "uv pip install --system requests",
            # venv 설치 옆에 붙은 전역 설치는 예외를 물려받지 않는다
            ".venv/bin/pip install a && pip install requests",
            ".venv/bin/pip install a; brew install ghidra",
        ):
            assert self._decision(tmp_path, command) == "deny", command
