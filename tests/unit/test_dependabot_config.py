"""Guards the dependabot configuration: ecosystems, weekly cadence, 7 day cooldown."""

from __future__ import annotations

from pathlib import Path

import yaml

CONFIG = Path(__file__).resolve().parents[2] / ".github" / "dependabot.yml"
REQUIRED_ECOSYSTEMS = {"uv", "github-actions"}
COOLDOWN_DAYS = 7
MAX_OPEN_PRS = 3


def load_updates() -> list[dict]:
    return yaml.safe_load(CONFIG.read_text(encoding="utf-8"))["updates"]


def test_both_ecosystems_are_configured():
    assert {u["package-ecosystem"] for u in load_updates()} == REQUIRED_ECOSYSTEMS


def test_every_ecosystem_has_seven_day_cooldown():
    for update in load_updates():
        assert update["cooldown"]["default-days"] == COOLDOWN_DAYS, update["package-ecosystem"]


def test_every_ecosystem_is_weekly_with_small_pr_limit_and_groups():
    for update in load_updates():
        name = update["package-ecosystem"]
        assert update["schedule"]["interval"] == "weekly", name
        assert update["open-pull-requests-limit"] <= MAX_OPEN_PRS, name
        assert update["groups"], name
