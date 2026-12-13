"""engine/claude.py wires the guard hooks into claude's --settings."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path


class TestClaudeEngineWiring:
    def test_guard_hook_settings_has_one_pretooluse_dispatcher_and_a_stop_hook(self) -> None:
        from slack_cli_agent.engine.guard_hooks import GUARD_DISPATCH_TIMEOUT_SEC, guard_hook_settings
        from slack_cli_agent.guard.pretool import dispatch

        settings = guard_hook_settings()
        pretool_groups = settings["hooks"]["PreToolUse"]
        assert len(pretool_groups) == 1
        assert pretool_groups[0]["matcher"] == "*"
        assert pretool_groups[0]["hooks"] == [{
            "type": "command",
            "command": shlex.join([sys.executable, str(dispatch.HOOK_SCRIPT)]),
            "timeout": GUARD_DISPATCH_TIMEOUT_SEC,
        }]

        stop_groups = settings["hooks"]["Stop"]
        assert len(stop_groups) == 1
        assert stop_groups[0]["matcher"] == "*"
        assert "finish_hook.py" in stop_groups[0]["hooks"][0]["command"]

        posttool_groups = settings["hooks"]["PostToolUse"]
        assert len(posttool_groups) == 1
        assert posttool_groups[0]["matcher"] == "*"
        assert "parallel_nudge.py" in posttool_groups[0]["hooks"][0]["command"]

    def test_build_command_settings_carry_progress_hook_and_bash_guard_together(
        self, tmp_path: Path
    ) -> None:
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.config.profile import Profile
        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.engine.base import EngineRequest
        from slack_cli_agent.engine.claude import ClaudeEngine
        from slack_cli_agent.engine.tool_selection import ToolSelection
        from slack_cli_agent.guard.pretool import dispatch

        profile = Profile.from_dict({
            "name": "example",
            "primary_engine": {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"),
        })
        engine = ClaudeEngine(profile, RuntimeSettings())
        req = EngineRequest(
            prompt="안녕",
            system_prompt="시스템 지침",
            session_id="11111111-1111-1111-1111-111111111111",
            resume=False,
            model="claude-sonnet-5",
            effort="medium",
            workdir=tmp_path,
            readable_dirs=(tmp_path,),
            tools=ToolSelection.allow(["Read", "Grep"]),
            trust_level=TrustLevel.GENERAL,
            progress_log=tmp_path / "progress" / "C1-1.0.log",
        )
        cmd = engine.build_command(req)
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        commands = [h["command"] for g in settings["hooks"]["PreToolUse"] for h in g["hooks"]]
        assert any("progress_hook.py" in c for c in commands)
        dispatcher = shlex.join([sys.executable, str(dispatch.HOOK_SCRIPT)])
        assert [c for c in commands if "guard/pretool" in c] == [dispatcher]
        assert settings["hooks"]["Stop"][0]["matcher"] == "*"
