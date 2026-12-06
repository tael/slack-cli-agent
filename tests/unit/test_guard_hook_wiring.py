"""engine/claude.py wires the guard hooks into claude's --settings."""

from __future__ import annotations

import json
import sys
from pathlib import Path


class TestClaudeEngineWiring:
    def test_guard_hook_settings_에_bash_가드_6개와_stop_훅이_있다(self) -> None:
        from slack_cli_agent.engine.claude import guard_hook_settings

        settings = guard_hook_settings()
        pretool_groups = settings["hooks"]["PreToolUse"]
        bash_group = next(g for g in pretool_groups if g["matcher"] == "Bash")
        commands = [h["command"] for h in bash_group["hooks"]]
        assert len(commands) == 6
        assert any("turn_budget.py" in c for c in commands)
        assert any("restart_guard.py" in c for c in commands)
        assert any("install_guard.py" in c for c in commands)
        assert any("scan_guard.py" in c for c in commands)
        assert any("sleep_poll_guard.py" in c for c in commands)
        assert any("wrapper_bypass_guard.py" in c for c in commands)
        assert all(c.startswith(sys.executable) for c in commands)

        stop_groups = settings["hooks"]["Stop"]
        assert len(stop_groups) == 1
        assert stop_groups[0]["matcher"] == "*"
        assert "finish_hook.py" in stop_groups[0]["hooks"][0]["command"]

        posttool_groups = settings["hooks"]["PostToolUse"]
        assert len(posttool_groups) == 1
        assert posttool_groups[0]["matcher"] == "*"
        assert "parallel_nudge.py" in posttool_groups[0]["hooks"][0]["command"]

    def test_build_command_의_settings에_progress_훅과_bash_가드가_함께_실린다(
        self, tmp_path: Path
    ) -> None:
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.config.profile import Profile
        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.engine.base import EngineRequest
        from slack_cli_agent.engine.claude import ClaudeEngine
        from slack_cli_agent.engine.tool_selection import ToolSelection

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
        pretool_groups = settings["hooks"]["PreToolUse"]
        matchers = [g["matcher"] for g in pretool_groups]
        assert "*" in matchers  # progress 훅
        assert "Bash" in matchers  # 가드 3종
        bash_group = next(g for g in pretool_groups if g["matcher"] == "Bash")
        assert len(bash_group["hooks"]) == 6
        assert settings["hooks"]["Stop"][0]["matcher"] == "*"
