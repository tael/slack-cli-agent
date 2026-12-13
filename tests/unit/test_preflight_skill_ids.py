"""Skill directory names must be plugin-safe ids."""

from __future__ import annotations

from pathlib import Path

from test_preflight_parity import make_profile

from slack_cli_agent.preflight.check import PreflightContext
from slack_cli_agent.preflight.skill_ids import SkillIdCheck


def _skill(root: Path, name: str) -> None:
    (root / name).mkdir(parents=True)
    (root / name / "SKILL.md").write_text("---\nname: x\n---\n", encoding="utf-8")


def _run(tmp_path: Path, *names: str):
    profile = make_profile(tmp_path)
    root = profile.paths.skill_files
    root.mkdir(parents=True)
    for name in names:
        _skill(root, name)
    return SkillIdCheck().run(PreflightContext(profile=profile))


def test_ascii_names_pass(tmp_path: Path) -> None:
    assert _run(tmp_path, "slack-read", "home_network", "v2.tools").ok is True


def test_korean_name_warns_without_blocking_boot(tmp_path: Path) -> None:
    result = _run(tmp_path, "slack-read", "슬랙조회")
    assert result.ok is False and result.fatal is False
    assert "슬랙조회" in result.detail and "slack-read" not in result.detail


def test_names_that_collapse_to_one_id_are_named_together(tmp_path: Path) -> None:
    result = _run(tmp_path, "영상흡수", "슬랙조회")
    assert "영상흡수" in result.detail and "슬랙조회" in result.detail and "----" in result.detail


def test_missing_skill_slot_passes(tmp_path: Path) -> None:
    assert SkillIdCheck().run(PreflightContext(profile=make_profile(tmp_path))).ok is True
