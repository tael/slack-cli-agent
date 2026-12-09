"""Build-time commit stamping, shared by setup.py and the runtime reader."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

BASE_VERSION = "0.1.0"
COMMIT_ENV = "SCA_BUILD_COMMIT"
STAMP_FILE = "BUILD_COMMIT"
_SHA = re.compile(r"[0-9a-f]{40}")


def build_commit(root: Path, env: dict[str, str] | None = None) -> str:
    """The commit being built: the environment variable, else git HEAD of `root`, else ""."""
    environ = os.environ if env is None else env
    explicit = environ.get(COMMIT_ENV, "").strip().lower()
    if explicit:
        if not _SHA.fullmatch(explicit):
            raise ValueError(f"{COMMIT_ENV} must be a 40-character hex commit, got {explicit!r}")
        return explicit
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    found = done.stdout.strip()
    return found if done.returncode == 0 and _SHA.fullmatch(found) else ""


def build_version(commit: str) -> str:
    return f"{BASE_VERSION}+g{commit[:12]}" if commit else BASE_VERSION
