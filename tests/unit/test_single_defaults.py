"""Defaults that more than one place could define must have one definition."""

from __future__ import annotations

import re
from pathlib import Path

from slack_cli_agent.config.profile import Profile, default_work_root
from slack_cli_agent.config.settings import DEFAULT_MAX_CONCURRENT, RuntimeSettings

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "slack_cli_agent"
MINIMAL = {
    "name": "example",
    "primary_engine": {"type": "claude", "binary": "claude", "model": "m"},
}


def test_profile_and_settings_use_the_single_defaults() -> None:
    assert Profile.from_dict(MINIMAL).work_root == default_work_root("example")
    assert RuntimeSettings().max_concurrent == DEFAULT_MAX_CONCURRENT


def test_work_root_default_is_defined_in_one_place() -> None:
    hits = [
        str(path.relative_to(REPO))
        for path in SRC.rglob("*.py")
        if re.search(r"Path\([\"']/Users/Shared|state_dir\s*/\s*[\"']work[\"']", path.read_text(encoding="utf-8"))
    ]
    assert hits == ["src/slack_cli_agent/config/profile.py"]


def test_new_bot_script_does_not_restate_the_defaults() -> None:
    text = (REPO / "tools" / "new-bot.sh").read_text(encoding="utf-8")
    assert "max_concurrent" not in text
    assert "/Users/Shared" not in text


def test_max_concurrent_default_is_a_literal_only_in_settings() -> None:
    hits = [
        str(path.relative_to(REPO))
        for path in SRC.rglob("*.py")
        if re.search(r"max_concurrent\s*(:\s*int)?\s*=\s*\d+", path.read_text(encoding="utf-8"))
    ]
    assert hits == []
