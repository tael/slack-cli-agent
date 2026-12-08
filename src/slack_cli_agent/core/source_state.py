# An editable install runs whatever the tree has checked out. The loaded modules
# are pinned to the commit the process booted on, while prompts and hook scripts
# are read from disk per request, so a branch switch or a pull after boot leaves
# the two on different commits and every request fails on files that are gone.
# Read from .git directly rather than through git: a subprocess per failed
# request is a cost the reporting path should not carry.

from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger(__name__)

_boot_commit: str | None = None


def _git_dir(root: Path) -> Path | None:
    for candidate in (root, *root.parents):
        marker = candidate / ".git"
        if marker.is_dir():
            return marker
        if marker.is_file():
            # A worktree or submodule: the file names the real directory.
            text = marker.read_text(encoding="utf-8").strip()
            if text.startswith("gitdir:"):
                target = Path(text.split(":", 1)[1].strip())
                return target if target.is_absolute() else (candidate / target).resolve()
    return None


def _ref_commit(git_dir: Path, ref: str) -> str:
    direct = git_dir / ref
    if direct.is_file():
        return direct.read_text(encoding="utf-8").strip()
    # A linked worktree keeps refs in the main .git, named by its commondir.
    commondir = git_dir / "commondir"
    if commondir.is_file():
        common = (git_dir / commondir.read_text(encoding="utf-8").strip()).resolve()
        shared = common / ref
        if shared.is_file():
            return shared.read_text(encoding="utf-8").strip()
        git_dir = common
    packed = git_dir / "packed-refs"
    if packed.is_file():
        for line in packed.read_text(encoding="utf-8").splitlines():
            if line.startswith("#") or " " not in line:
                continue
            commit, name = line.split(" ", 1)
            if name.strip() == ref:
                return commit.strip()
    return ""


def head_commit(root: Path) -> str:
    """The commit checked out in the tree holding `root`, or "" when there is none.

    An empty value claims nothing: a wheel install has no git tree, and
    reporting drift there would be a guess.
    """
    try:
        git_dir = _git_dir(root)
        if git_dir is None:
            return ""
        head = git_dir / "HEAD"
        if not head.is_file():
            return ""
        text = head.read_text(encoding="utf-8").strip()
        if text.startswith("ref:"):
            return _ref_commit(git_dir, text.split(":", 1)[1].strip())
        return text
    except OSError:
        log.warning("기동 커밋을 읽지 못했다 : %s", root, exc_info=True)
        return ""


def package_source_root() -> Path:
    return Path(__file__).resolve().parents[2]


def record_boot_commit(root: Path | None = None) -> str:
    """Pins the commit the loaded code came from, for later comparison."""
    global _boot_commit
    _boot_commit = head_commit(root if root is not None else package_source_root())
    return _boot_commit


def boot_commit() -> str:
    return _boot_commit or ""


def forget_boot_commit() -> None:
    global _boot_commit
    _boot_commit = None


def changed_since_boot(root: Path | None = None) -> bool:
    """Whether the installed source moved since boot.

    False unless both commits are known: an unrecorded boot or a tree without
    git must not accuse a deploy that may not have happened.
    """
    if not _boot_commit:
        return False
    current = head_commit(root if root is not None else package_source_root())
    return bool(current) and current != _boot_commit
