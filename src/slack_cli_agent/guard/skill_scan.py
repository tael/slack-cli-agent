"""The bot's installed skills, by name and description.

Standard library only.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

SKILLS_MAX = 30
SKILL_DESC_CHARS = 800
SKILL_SCAN_MAX_DEPTH = 3


def _frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    fields: dict[str, str] = {}
    for line in text[3:end].splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() and not line.startswith((" ", "\t")):
            fields[key.strip()] = value.strip().strip("'\"")
    return fields


def _skill_files(root: Path) -> list[Path]:
    # Path.glob("**") does not descend into a symlinked directory, which is how
    # a package-shipped skill reaches the skill directory.
    found: list[Path] = []
    for current, dirs, files in os.walk(root, followlinks=True):
        depth = len(Path(current).relative_to(root).parts)
        if "SKILL.md" in files:
            found.append(Path(current) / "SKILL.md")
        if depth >= SKILL_SCAN_MAX_DEPTH:
            dirs.clear()
    return sorted(found)


def scan_skills(root: Path) -> list[dict[str, str]]:
    """Skills under ``root`` (``<name>/SKILL.md``, one level, symlinks followed),
    as name and description from the frontmatter. Sorted by name."""
    found: dict[str, dict[str, str]] = {}
    with contextlib.suppress(OSError):
        for skill_md in _skill_files(root):
            with contextlib.suppress(OSError, UnicodeDecodeError):
                meta = _frontmatter(skill_md.read_text(encoding="utf-8"))
                name = meta.get("name") or skill_md.parent.name
                if name not in found:
                    found[name] = {
                        "name": name,
                        "description": " ".join(meta.get("description", "").split())[:SKILL_DESC_CHARS],
                        "path": str(skill_md),
                    }
    return [found[k] for k in sorted(found)][:SKILLS_MAX]
