"""The profile's TCC exempt paths reach the claude child as SCA_TCC_EXEMPT_PATHS."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from test_engine import SETTINGS, FakeCompleted, RecordingEngine, claude_profile, request

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.runner import EngineRunner


def test_profile_tcc_exempt_paths_reach_claude_child_env(tmp_path: Path) -> None:
    """settings.tcc_exempt_paths becomes SCA_TCC_EXEMPT_PATHS in the claude child, where scan_guard reads it."""
    import os

    from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy

    settings = RuntimeSettings().override({"tcc_exempt_paths": ["/dummy/one", "/dummy/two"]})
    captured_env: list[Any] = []

    def fake_subprocess(cmd, cwd, timeout, env=None):
        captured_env.append(env)
        return FakeCompleted(stdout="답변", returncode=0)

    runner = EngineRunner(
        settings, subprocess_runner=fake_subprocess,
        environment_policy=ClaudeEnvironmentPolicy("test"), source_env={"PATH": "/bin"},
    )
    runner.run(RecordingEngine(claude_profile(tmp_path), settings), request())
    assert captured_env[0]["SCA_TCC_EXEMPT_PATHS"] == os.pathsep.join(["/dummy/one", "/dummy/two"])

def test_no_tcc_exempt_paths_leaves_the_child_env_without_the_variable(tmp_path: Path) -> None:
    from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy

    captured_env: list[Any] = []

    def fake_subprocess(cmd, cwd, timeout, env=None):
        captured_env.append(env)
        return FakeCompleted(stdout="답변", returncode=0)

    runner = EngineRunner(
        SETTINGS, subprocess_runner=fake_subprocess,
        environment_policy=ClaudeEnvironmentPolicy("test"), source_env={"PATH": "/bin"},
    )
    runner.run(RecordingEngine(claude_profile(tmp_path), SETTINGS), request())
    assert "SCA_TCC_EXEMPT_PATHS" not in captured_env[0]
