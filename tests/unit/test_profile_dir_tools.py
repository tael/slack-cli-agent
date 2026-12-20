"""Shell tools resolve the profile directory the same way the bot does."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("XDG_CONFIG_HOME", "SLACK_CLI_AGENT_PROFILE_DIR")}
    env["HOME"] = str(tmp_path)
    env.update(extra)
    return env


def _profile_dir(env: dict[str, str]) -> str:
    out = subprocess.run([str(REPO / "tools" / "profile-dir.sh")], env=env, capture_output=True, text=True, check=True)
    return out.stdout.strip()


def test_defaults_to_the_user_config_directory(tmp_path: Path) -> None:
    assert _profile_dir(_env(tmp_path)) == str(tmp_path / ".config" / "slack-cli-agent" / "profiles")


def test_follows_the_environment_override(tmp_path: Path) -> None:
    chosen = tmp_path / "elsewhere"
    assert _profile_dir(_env(tmp_path, SLACK_CLI_AGENT_PROFILE_DIR=str(chosen))) == str(chosen)


@pytest.mark.slow
def test_synced_wrapper_points_at_the_user_profile_directory(tmp_path: Path) -> None:
    (tmp_path / ".testbot").mkdir()
    profiles = tmp_path / "profiles"
    env = _env(tmp_path, SLACK_CLI_AGENT_PROFILE_DIR=str(profiles))
    subprocess.run(
        [str(REPO / "tools" / "sync-run-sh.sh"), "testbot"], env=env, capture_output=True, text=True, check=True
    )
    run_sh = (tmp_path / ".testbot" / "run.sh").read_text(encoding="utf-8")
    assert f'--profile-dir "{profiles}"' in run_sh
    assert "__" not in run_sh.replace("__file__", "")
    assert f"{REPO}/profiles" not in run_sh
