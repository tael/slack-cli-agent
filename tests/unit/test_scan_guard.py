"""PreToolUse scan_guard: a scan of all of disk, home or ~/Library is denied or pruned."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import scan_guard


class TestScanGuard:
    def test_library를_제외해도_rg_홈_전체_스캔은_거부한다(self, tmp_path: Path) -> None:
        """전용 HOME 환경에서도 실제 계정 홈 699.6초 지연 명령을 차단한다."""
        log_path = tmp_path / hookkit.GUARD_LOG_FILE
        payload = {
            "tool_name": "Bash",
            "session_id": "sg-wide-rg",
            "cwd": "/Users/Shared/guchipachi-work",
            "tool_input": {
                "command": (
                    f"rg -n 'goal_unfinished' {scan_guard.HOME} --glob '*.py' "
                    "--glob '!Library/**' --glob '!**/.git/**' 2>/dev/null | head -80"
                ),
            },
        }
        result, proc = run_hook(
            scan_guard.HOOK_SCRIPT, payload, {"SCA_STATE_DIR": str(tmp_path)}
        )
        assert proc.returncode == 0
        assert result is not None
        hook_out = result["hookSpecificOutput"]
        assert hook_out["permissionDecision"] == "deny"
        assert "홈 전체" in hook_out["permissionDecisionReason"]
        assert "699.6" not in hook_out["permissionDecisionReason"]
        assert len(log_path.read_text(encoding="utf-8").strip().splitlines()) == 1

    @pytest.mark.parametrize(
        "command",
        [
            "find / -iname 'channels.json'",
            "find /System/Volumes/Data -name x",
            "find /Users -name x",
            f"find {scan_guard.HOME} -name x",
            "sudo find / -name x",
            "bash -c \"find / -name x\"",
        ],
    )
    def test_find_디스크_홈_전체_스캔은_재작성_없이_거부한다(self, tmp_path: Path, command: str) -> None:
        log_path = tmp_path / hookkit.GUARD_LOG_FILE
        payload = {
            "tool_name": "Bash",
            "session_id": "sg-1",
            "cwd": "/tmp",
            "tool_input": {"command": command},
        }
        result, proc = run_hook(
            scan_guard.HOOK_SCRIPT, payload, {"SCA_STATE_DIR": str(tmp_path)}
        )
        assert proc.returncode == 0
        assert result is not None
        hook_out = result["hookSpecificOutput"]
        assert hook_out["permissionDecision"] == "deny"
        assert "updatedInput" not in hook_out
        assert len(log_path.read_text(encoding="utf-8").strip().splitlines()) == 1

    def test_find_루트_거부_사유에_금지_문구가_들어간다(self, tmp_path: Path) -> None:
        payload = {
            "tool_name": "Bash",
            "session_id": "sg-1b",
            "cwd": "/tmp",
            "tool_input": {"command": "find / -name x"},
        }
        result, _ = run_hook(scan_guard.HOOK_SCRIPT, payload, {"SCA_STATE_DIR": str(tmp_path)})
        assert result is not None
        assert "전체 find 는 금지다" in result["hookSpecificOutput"]["permissionDecisionReason"]

    def test_find_허용_maxdepth_이하는_통과한다(self, tmp_path: Path) -> None:
        payload = {
            "tool_name": "Bash",
            "session_id": "sg-1c",
            "cwd": "/tmp",
            "tool_input": {"command": "find / -maxdepth 2 -name x"},
        }
        result, proc = run_hook(scan_guard.HOOK_SCRIPT, payload, {"SCA_STATE_DIR": str(tmp_path)})
        assert proc.returncode == 0
        assert result is None

    def test_보호경로가_없는_find는_통과한다(self, tmp_path: Path) -> None:
        log_path = tmp_path / hookkit.GUARD_LOG_FILE
        payload = {
            "tool_name": "Bash",
            "session_id": "sg-2",
            "cwd": "/tmp",
            "tool_input": {"command": "find /tmp -maxdepth 2 -name 'x.txt'"},
        }
        result, proc = run_hook(
            scan_guard.HOOK_SCRIPT, payload, {"SCA_STATE_DIR": str(tmp_path)}
        )
        assert proc.returncode == 0
        assert result is None
        assert not log_path.exists()


@pytest.mark.parametrize(
    ("segment", "cwd", "denied"),
    [
        ("find / -name x", "/tmp", "전체 find 는 금지다"),
        ("find / -maxdepth 2 -name x", "/tmp", None),
        ("find / -maxdepth 3 -name x", "/tmp", "전체 find 는 금지다"),
        ("find /Users -maxdepth 1 -name x", "/tmp", None),
        ("find /Users -name x", "/tmp", "전체 find 는 금지다"),
        (f"find {scan_guard.HOME} -name x", "/tmp", "전체 find 는 금지다"),
        (f"find {scan_guard.HOME}/Library/Messages -name x", "/tmp", "~/Library"),
        (f"find {scan_guard.HOME}/Library/Logs -name x", "/tmp", None),
        ("find /tmp -name x", "/tmp", None),
        ("find . -name x", "/", "전체 find 는 금지다"),
        ("find . -name x", "/tmp", None),
        ("find . -name x", None, None),
        ("find / -name x -delete", "/tmp", "전체 find 는 금지다"),
        ("find / -name x -exec ls {} ;", "/tmp", "전체 find 는 금지다"),
        ("timeout 5 find / -name x", "/tmp", "전체 find 는 금지다"),
        ("ls /", "/tmp", None),
    ],
)
def test_check_find_사례(segment: str, cwd: str | None, denied: str | None) -> None:
    result = scan_guard.check_find(segment, cwd)
    if denied is None:
        assert result is None
        return
    assert result is not None
    assert denied in result


def _bash(command: str, cwd: str = "/tmp") -> dict[str, Any]:
    return {"tool_name": "Bash", "session_id": "sg", "cwd": cwd, "tool_input": {"command": command}}


@pytest.mark.parametrize(
    "command",
    [
        "python3 -c \"print('find / -name x')\"",
        "echo 'grep -r x /' > note.txt",
        "cat > run.sh <<'EOF'\nfind / -name x\nEOF",
        "cat > run.sh << EOF\ngrep -rn x /\nEOF\nchmod +x run.sh",
        "git commit -m 'find / 로 찾던 것을 고침'",
        'git commit -m "정리; find / 대신 등록 설정을 본다"',
        'echo "결과 | grep -r x / 로 찾음" >> note.txt',
    ],
)
def test_실행하지_않는_글자는_훑기가_아니다(command: str) -> None:
    result, proc = run_hook(scan_guard.HOOK_SCRIPT, _bash(command))
    assert proc.returncode == 0
    assert result is None


def test_셸이_실행하는_heredoc_본문은_본다() -> None:
    result, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash("bash <<'EOF'\nfind / -name x\nEOF"))
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_cd_뒤의_find_점은_cd_한_경로를_훑는다() -> None:
    result, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash("cd / && find . -name x"))
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_cd_뒤의_재귀_grep_점은_cd_한_경로로_판정한다() -> None:
    denied, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash("cd / && grep -rn x ."))
    assert denied is not None
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    passed, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash("cd /tmp && grep -rn x .", cwd=scan_guard.HOME))
    assert passed is None


def test_상대_경로는_점_꼴만_cd_기준으로_푼다() -> None:
    assert scan_guard.check_segment("grep -rn x .", "/") is not None
    assert scan_guard.check_segment("grep -rn x ../..", "/a/b") is not None
    assert scan_guard.check_segment("grep -rn Library src", scan_guard.HOME) is None
    assert scan_guard.check_segment("grep -rn x .", None) is None
