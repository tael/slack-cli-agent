"""Where the probe tools look for a bot profile.

A checkout keeps example profiles under `profiles/`; an installed bot reads
`default_profile_write_dir()`. The repository directory comes first so a profile
that exists there keeps winning, and the installed directory is the fallback.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from slack_cli_agent.config.paths import default_profile_write_dir  # noqa: E402

NAME_PATTERN = re.compile(r"\A[a-z0-9_-]+\Z")


def profile_dirs(repo: Path = REPO, installed: Path | None = None) -> list[Path]:
    """Search order: the repository `profiles/`, then the installed profile directory."""
    return [repo / "profiles", installed if installed is not None else default_profile_write_dir()]


def profile_path(name: str, dirs: list[Path] | None = None) -> Path | None:
    """The first `<name>.json` found in `dirs`, or None."""
    if not NAME_PATTERN.match(name):
        return None
    for base in dirs if dirs is not None else profile_dirs():
        candidate = base / f"{name}.json"
        if candidate.is_file():
            return candidate
    return None


def profile_dict(name: str, dirs: list[Path] | None = None) -> dict[str, Any]:
    """The raw profile JSON, `{}` when it is missing, unreadable or not an object."""
    path = profile_path(name, dirs)
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def profile_names(dirs: list[Path] | None = None) -> list[str]:
    """Profile names across `dirs`, without the example profiles."""
    names: set[str] = set()
    for base in dirs if dirs is not None else profile_dirs():
        if base.is_dir():
            names.update(p.stem for p in base.glob("*.json") if not p.stem.startswith("example"))
    return sorted(names)
