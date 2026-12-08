"""PreToolUse restart_guard: a turn must not restart or kill its own bot."""

from __future__ import annotations

import subprocess
from typing import Any, ClassVar

import pytest
from hook_support import run_hook

from slack_cli_agent.guard.pretool import restart_guard


class TestRestartGuard:
    def _run(
        self, command: str, env: dict[str, str] | None = None
    ) -> tuple[dict[str, Any] | None, subprocess.CompletedProcess[str]]:
        payload = {"tool_name": "Bash", "session_id": "s1", "tool_input": {"command": command}}
        return run_hook(restart_guard.HOOK_SCRIPT, payload, env)

    def test_launchctl_kickstart_은_거부한다(self) -> None:
        result, proc = self._run("launchctl kickstart -k gui/501/local.guchipachi.worker")
        assert proc.returncode == 0
        assert result is not None
        hook_out = result["hookSpecificOutput"]
        assert hook_out["hookEventName"] == "PreToolUse"
        assert hook_out["permissionDecision"] == "deny"

    def test_launchctl_list_조회는_통과한다(self) -> None:
        result, proc = self._run("launchctl list | grep guchipachi")
        assert proc.returncode == 0
        assert result is None

    def test_재기동_스크립트는_거부한다(self) -> None:
        result, proc = self._run("~/.guchipachi-sca/apply-restart.sh")
        assert proc.returncode == 0
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    @pytest.mark.parametrize(
        "command",
        [
            "./apply.sh",
            "cd ~/Projects/mametchi-slack-bot && ./apply.sh",
            "bash ~/Projects/mametchi-slack-bot/apply.sh",
            "nohup bash -x restart.sh &",
            "sh -c './apply-restart.sh'",
            "echo hi; restart.sh",
            "source apply.sh",
            "VAR=1 env FOO=2 apply.sh",
        ],
    )
    def test_스크립트_실행_위치면_거부한다(self, command: str) -> None:
        result, _ = self._run(command)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    @pytest.mark.parametrize(
        "command",
        [
            "test -e ~/Projects/mametchi-slack-bot/apply.sh && echo exists",
            "ls -la apply.sh",
            "grep -n restart apply-restart.sh",
            "cat ~/Projects/mametchi-slack-bot/restart.sh | head",
            "git diff -- apply.sh",
        ],
    )
    def test_스크립트를_읽기만_하면_통과한다(self, command: str) -> None:
        result, proc = self._run(command)
        assert proc.returncode == 0
        assert result is None

    def test_마커경로가_있으면_사유에_담긴다(self) -> None:
        result, proc = self._run(
            "launchctl stop local.guchipachi.worker",
            {"RESTART_GUARD_MARKER": "/tmp/apply-request"},
        )
        assert proc.returncode == 0
        assert result is not None
        assert "/tmp/apply-request" in result["hookSpecificOutput"]["permissionDecisionReason"]

    _SVC: ClassVar[dict[str, str]] = {"RESTART_GUARD_SERVICES": "local.deagent.worker,local.deagent.ingress"}

    def test_봇_서비스가_아닌_작업_등록은_통과한다(self) -> None:
        cmd = (
            "cp ~/.deagent/local.deagent.autoupdate.plist ~/Library/LaunchAgents/ && "
            "launchctl bootstrap gui/$(id -u) "
            "~/Library/LaunchAgents/local.deagent.autoupdate.plist && "
            "launchctl print gui/$(id -u)/local.deagent.autoupdate"
        )
        result, proc = self._run(cmd, self._SVC)
        assert proc.returncode == 0
        assert result is None

    def test_봇_서비스_kickstart_는_서비스목록이_있어도_거부한다(self) -> None:
        result, _ = self._run("launchctl kickstart -k gui/$(id -u)/local.deagent.worker", self._SVC)
        assert result is not None
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert "다른 launchd 작업" in reason

    def test_봇_서비스_plist_bootout_은_거부한다(self) -> None:
        result, _ = self._run(
            "launchctl bootout gui/501 ~/Library/LaunchAgents/local.deagent.ingress.plist",
            self._SVC,
        )
        assert result is not None

    def test_변수로_가린_대상은_거부한다(self) -> None:
        result, _ = self._run("launchctl kickstart -k gui/$(id -u)/$LABEL", self._SVC)
        assert result is not None

    def test_같은_명령의_뒤쪽_세그먼트가_봇서비스면_거부한다(self) -> None:
        result, _ = self._run(
            "launchctl bootstrap gui/501 /tmp/x.plist; launchctl stop local.deagent.worker",
            self._SVC,
        )
        assert result is not None

    def test_봇라벨을_겨냥한_kill_은_거부한다(self) -> None:
        result, proc = self._run(
            "pkill -f local.guchipachi.worker", {"RESTART_GUARD_LABELS": "local.guchipachi.worker"}
        )
        assert proc.returncode == 0
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_무관한_프로세스_kill_은_통과한다(self) -> None:
        result, proc = self._run(
            "pkill -f some_unrelated_job", {"RESTART_GUARD_LABELS": "local.guchipachi.worker"}
        )
        assert proc.returncode == 0
        assert result is None

    def test_라벨이_없으면_일반_kill_은_통과한다(self) -> None:
        result, proc = self._run("kill 12345")
        assert proc.returncode == 0
        assert result is None

    def test_재기동과_무관한_명령은_통과한다(self) -> None:
        result, proc = self._run("echo restart please")
        assert proc.returncode == 0
        assert result is None


def test_restart_guard_env_에_서비스_라벨이_있다() -> None:
    from types import SimpleNamespace

    from slack_cli_agent.core.application import Application

    fake = SimpleNamespace(
        _profile=SimpleNamespace(
            launch_label="local.deagent",
            paths=SimpleNamespace(apply_requests=("/tmp/req", "/tmp/run")),
        )
    )
    env = Application.restart_guard_env(fake)  # type: ignore[arg-type]
    assert env["RESTART_GUARD_SERVICES"] == "local.deagent.worker,local.deagent.ingress"

    @pytest.mark.parametrize(
        "command",
        [
            "cat > \"/tmp/x/apply.sh\" <<'EOF'\n./apply.sh\nlaunchctl kickstart x\nEOF",
            "cat >> /tmp/x/restart.sh <<EOF\nbash apply.sh\nEOF",
            "echo '#!/bin/sh' > ./apply.sh && chmod +x /tmp/x/apply.sh",
        ],
    )
    def test_스크립트를_쓰기만_하면_통과한다(self, command: str) -> None:
        result, proc = self._run(command)
        assert proc.returncode == 0
        assert result is None

    @pytest.mark.parametrize(
        "command",
        [
            "bash apply.sh",
            "./apply.sh",
            "sh -c './apply.sh'",
            "cat > /tmp/x/apply.sh <<'EOF'\nx\nEOF\nbash /tmp/x/apply.sh",
            "bash apply.sh > /tmp/log 2>&1",
            "echo hi > /tmp/o; ./apply.sh",
        ],
    )
    def test_쓴_뒤_실행하거나_리디렉션이_있어도_실행은_거부한다(self, command: str) -> None:
        result, _ = self._run(command)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
