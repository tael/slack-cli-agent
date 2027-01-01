"""Reads the install checkout's git state."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

GIT_TIMEOUT_SEC = 5.0

GitRunner = Callable[[list[str]], str | None]


def git_in(directory: Path) -> GitRunner:
    """Runs a git query in `directory`; any failure (no git, not a checkout, hang) is None.

    Without --no-optional-locks a status killed by the timeout leaves index.lock
    behind, and every later write to the checkout fails.
    """

    def run(args: list[str]) -> str | None:
        try:
            done = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(directory), *args],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=GIT_TIMEOUT_SEC, check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    return run


def install_root(package_dir: Path) -> Path | None:
    """The git checkout the package is installed from, for an editable install.

    A wheel inside some other repository (a venv under a project) is not
    this package's checkout, so the package must sit at <root>/src/<name>.
    """
    top = git_in(package_dir)(["rev-parse", "--show-toplevel"])
    if not top:
        return None
    root = Path(top).resolve()
    if (root / "src" / package_dir.name).resolve() != package_dir.resolve():
        return None
    return root


def head_and_dirty(runner: GitRunner) -> tuple[str, bool]:
    """(HEAD, tracked changes present); ("", False) when git can't say."""
    head = runner(["rev-parse", "HEAD"])
    if not head:
        return ("", False)
    status = runner(["status", "--porcelain", "--untracked-files=no"])
    return (head, bool(status))
