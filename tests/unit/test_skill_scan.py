"""The skill list handed to a turn is read from each SKILL.md frontmatter."""

from __future__ import annotations

from pathlib import Path

from slack_cli_agent.guard.skill_scan import scan_skills


def _skill(root: Path, name: str, description: str) -> None:
    (root / name).mkdir()
    (root / name / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n본문\n", encoding="utf-8",
    )


def test_reads_skill_list_from_frontmatter(tmp_path: Path) -> None:
    _skill(tmp_path, "browser", "브라우저 조작")
    assert [(s["name"], s["description"]) for s in scan_skills(tmp_path)] == [("browser", "브라우저 조작")]


def test_trailing_trigger_word_in_description_is_not_truncated(tmp_path: Path) -> None:
    _skill(tmp_path, "casting", "쓰임" * 200 + ' 트리거 - "팀으로 해줘".')
    assert "팀으로 해줘" in scan_skills(tmp_path)[0]["description"]
