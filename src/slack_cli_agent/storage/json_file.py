"""Reading a small JSON state file that may be missing or damaged."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def read_json_mapping(path: Path) -> dict[str, Any]:
    """The JSON object in `path`; empty when the file is missing, unreadable,
    not valid JSON or not an object."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
