"""Finder and sync-client leftovers must not be tracked, assets included."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# AppleDouble (._x), .DS_Store, Finder/iCloud interrupted copies (.!NNNN!x), and Icon\r.
LITTER = re.compile(r"^(\._.*|\.DS_Store|\.!\d+!.*|Icon\r)$")


def finder_leftovers(names: list[str]) -> list[str]:
    return [name for name in names if name and LITTER.match(Path(name).name)]


def _tracked_names() -> list[str]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        # No .git (export or sdist): every file under the tree stands in for the tracked set.
        return [str(path.relative_to(REPO_ROOT)) for path in REPO_ROOT.rglob("*") if path.is_file()]
    return out.split("\0")


def test_no_tracked_file_is_a_finder_leftover() -> None:
    assert finder_leftovers(_tracked_names()) == []


def test_leftovers_are_found_in_a_given_list() -> None:
    names = ["src/a.py", "assets/._icon.png", "assets/.DS_Store", "docs/x.md"]
    assert finder_leftovers(names) == ["assets/._icon.png", "assets/.DS_Store"]


def test_the_pattern_catches_the_known_leftovers() -> None:
    for name in ("._a.png", ".DS_Store", ".!73544!default-bot-icon.png"):
        assert LITTER.match(name)
    assert not LITTER.match("default-bot-icon.png")
