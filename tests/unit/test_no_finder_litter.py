"""Finder and sync-client leftovers must not be tracked, assets included."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# AppleDouble (._x), .DS_Store, Finder/iCloud interrupted copies (.!NNNN!x), and Icon\r.
LITTER = re.compile(r"^(\._.*|\.DS_Store|\.!\d+!.*|Icon\r)$")


def test_no_tracked_file_is_a_finder_leftover() -> None:
    out = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout
    found = [name for name in out.split("\0") if name and LITTER.match(Path(name).name)]
    assert found == []


def test_the_pattern_catches_the_known_leftovers() -> None:
    for name in ("._a.png", ".DS_Store", ".!73544!default-bot-icon.png"):
        assert LITTER.match(name)
    assert not LITTER.match("default-bot-icon.png")
