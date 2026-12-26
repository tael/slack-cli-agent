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

    def test_launchctl_kickstart_is_rejected(self) -> None:
        result, proc = self._run("launchctl kickstart -k gui/501/local.guchipachi.worker")
        assert proc.returncode == 0
        assert result is not None
        hook_out = result["hookSpecificOutput"]
        assert hook_out["hookEventName"] == "PreToolUse"
        assert hook_out["permissionDecision"] == "deny"

    def test_launchctl_list_lookup_passes_through(self) -> None:
        result, proc = self._run("launchctl list | grep guchipachi")
        assert proc.returncode == 0
        assert result is None

    def test_rejects_restart_script(self) -> None:
        result, proc = self._run("~/.guchipachi-sca/apply-restart.sh")
        assert proc.returncode == 0
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    @pytest.mark.parametrize(
        "command",
        [
            "./apply.sh",
            "cd ~/Projects/examplebot-slack-bot && ./apply.sh",
            "bash ~/Projects/examplebot-slack-bot/apply.sh",
            "nohup bash -x restart.sh &",
            "sh -c './apply-restart.sh'",
            "echo hi; restart.sh",
            "source apply.sh",
            "VAR=1 env FOO=2 apply.sh",
        ],
    )
    def test_rejects_at_script_execution_location(self, command: str) -> None:
        result, _ = self._run(command)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    @pytest.mark.parametrize(
        "command",
        [
            "test -e ~/Projects/examplebot-slack-bot/apply.sh && echo exists",
            "ls -la apply.sh",
            "grep -n restart apply-restart.sh",
            "cat ~/Projects/examplebot-slack-bot/restart.sh | head",
            "git diff -- apply.sh",
        ],
    )
    def test_only_reading_script_passes(self, command: str) -> None:
        result, proc = self._run(command)
        assert proc.returncode == 0
        assert result is None

    def test_the_marker_path_goes_into_the_reason_when_present(self) -> None:
        result, proc = self._run(
            "launchctl stop local.guchipachi.worker",
            {"RESTART_GUARD_MARKER": "/tmp/apply-request"},
        )
        assert proc.returncode == 0
        assert result is not None
        assert "/tmp/apply-request" in result["hookSpecificOutput"]["permissionDecisionReason"]

    _SVC: ClassVar[dict[str, str]] = {"RESTART_GUARD_SERVICES": "local.deagent.worker,local.deagent.ingress"}

    def test_job_registration_not_for_bot_service_passes(self) -> None:
        cmd = (
            "cp ~/.deagent/local.deagent.autoupdate.plist ~/Library/LaunchAgents/ && "
            "launchctl bootstrap gui/$(id -u) "
            "~/Library/LaunchAgents/local.deagent.autoupdate.plist && "
            "launchctl print gui/$(id -u)/local.deagent.autoupdate"
        )
        result, proc = self._run(cmd, self._SVC)
        assert proc.returncode == 0
        assert result is None

    def test_bot_service_kickstart_is_rejected_even_with_service_list(self) -> None:
        result, _ = self._run("launchctl kickstart -k gui/$(id -u)/local.deagent.worker", self._SVC)
        assert result is not None
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert "다른 launchd 작업" in reason

    def test_bot_service_plist_bootout_is_rejected(self) -> None:
        result, _ = self._run(
            "launchctl bootout gui/501 ~/Library/LaunchAgents/local.deagent.ingress.plist",
            self._SVC,
        )
        assert result is not None

    def test_a_target_hidden_by_a_variable_is_rejected(self) -> None:
        result, _ = self._run("launchctl kickstart -k gui/$(id -u)/$LABEL", self._SVC)
        assert result is not None

    def test_rejects_when_a_later_segment_of_same_command_is_bot_service(self) -> None:
        result, _ = self._run(
            "launchctl bootstrap gui/501 /tmp/x.plist; launchctl stop local.deagent.worker",
            self._SVC,
        )
        assert result is not None

    def test_rejects_kill_targeting_bot_label(self) -> None:
        result, proc = self._run(
            "pkill -f local.guchipachi.worker", {"RESTART_GUARD_LABELS": "local.guchipachi.worker"}
        )
        assert proc.returncode == 0
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_an_unrelated_process_kill_passes(self) -> None:
        result, proc = self._run(
            "pkill -f some_unrelated_job", {"RESTART_GUARD_LABELS": "local.guchipachi.worker"}
        )
        assert proc.returncode == 0
        assert result is None

    def test_without_a_label_a_plain_kill_passes(self) -> None:
        result, proc = self._run("kill 12345")
        assert proc.returncode == 0
        assert result is None

    def test_command_unrelated_to_restart_passes(self) -> None:
        result, proc = self._run("echo restart please")
        assert proc.returncode == 0
        assert result is None


def test_restart_guard_env_has_the_service_label() -> None:
    from types import SimpleNamespace

    from slack_cli_agent.core.wiring.slack_ports import SlackPortsWiring

    fake = SimpleNamespace(
        _profile=SimpleNamespace(
            launch_label="local.deagent",
            paths=SimpleNamespace(apply_requests=("/tmp/req", "/tmp/run")),
        )
    )
    env = SlackPortsWiring(fake).restart_guard_env()  # type: ignore[arg-type]
    assert env["RESTART_GUARD_SERVICES"] == "local.deagent.worker,local.deagent.ingress"

    @pytest.mark.parametrize(
        "command",
        [
            "cat > \"/tmp/x/apply.sh\" <<'EOF'\n./apply.sh\nlaunchctl kickstart x\nEOF",
            "cat >> /tmp/x/restart.sh <<EOF\nbash apply.sh\nEOF",
            "echo '#!/bin/sh' > ./apply.sh && chmod +x /tmp/x/apply.sh",
        ],
    )
    def test_only_writing_script_passes(self, command: str) -> None:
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
    def test_execution_is_rejected_when_run_after_write_or_with_redirection(self, command: str) -> None:
        result, _ = self._run(command)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


class TestConstantAssignmentResolved:
    _SVC: ClassVar[dict[str, str]] = {"RESTART_GUARD_SERVICES": "local.deagent.worker"}

    def _run(self, command: str) -> dict[str, Any] | None:
        payload = {"tool_name": "Bash", "session_id": "s1", "tool_input": {"command": command}}
        return run_hook(restart_guard.HOOK_SCRIPT, payload, self._SVC)[0]

    def test_literal_assignment_of_other_service_passes(self) -> None:
        cmd = "P=~/Library/LaunchAgents/com.x.web.plist\nlaunchctl bootout gui/$(id -u) $P"
        assert self._run(cmd) is None

    def test_literal_assignment_of_own_service_denies(self) -> None:
        cmd = 'P="$HOME/a/local.deagent.worker.plist"; launchctl bootout gui/$(id -u) "$P"'
        assert self._run(cmd) is not None
        cmd = "P=/a/local.deagent.worker.plist; launchctl bootout gui/$(id -u) ${P}"
        assert self._run(cmd) is not None

    def test_unresolved_variable_still_denies(self) -> None:
        assert self._run("launchctl bootout gui/$(id -u) $P") is not None

    def test_reassigned_variable_stays_unresolved(self) -> None:
        cmd = "P=/a/other.plist; P=/a/local.deagent.worker.plist; launchctl bootout gui/$(id -u) $P"
        assert self._run(cmd) is not None
