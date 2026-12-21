"""Shared cache for the whole-repo ratchet tests, so each file is listed, read and parsed once per process.

The checkers in tools/ stay unchanged. A test calls `share_repo_scan(monkeypatch)`
and the checkers then read repo files and parse source through this cache.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

_original_read_text = Path.read_text
_original_parse = ast.parse


#: check_comments.tracked_files as it was before any patch, captured on first use.
_UNPATCHED_TRACKED: dict[str, Callable[[], list[Path] | None]] = {}


@lru_cache(maxsize=1)
def _git_tracked() -> tuple[str, ...] | None:
    paths = _UNPATCHED_TRACKED["check_comments"]()
    if paths is None:
        return None
    return tuple(path.relative_to(REPO_ROOT).as_posix() for path in paths)


def tracked_paths() -> list[Path] | None:
    """Tracked files that exist on disk, or None where git cannot answer (an export)."""
    names = _git_tracked()
    if names is None:
        return None
    return [REPO_ROOT / name for name in names if (REPO_ROOT / name).is_file()] or None


@cache
def _read_keyed(path: str, mtime_ns: int, size: int, encoding: str | None, errors: str | None) -> str:
    return _original_read_text(Path(path), encoding=encoding, errors=errors)


def _cached_read_text(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
    try:
        resolved = self if self.is_absolute() else Path.cwd() / self
        if not resolved.is_relative_to(REPO_ROOT):
            return _original_read_text(self, encoding=encoding, errors=errors)
        info = resolved.stat()
    except OSError:
        return _original_read_text(self, encoding=encoding, errors=errors)
    return _read_keyed(str(resolved), info.st_mtime_ns, info.st_size, encoding, errors)


@cache
def _parse_source(source: str) -> ast.Module:
    return _original_parse(source)


def _cached_parse(source: Any, *args: Any, **kwargs: Any) -> Any:
    # Only the plain one-argument module parse is shared; the callers only read the tree.
    if isinstance(source, str) and not args and not kwargs:
        return _parse_source(source)
    return _original_parse(source, *args, **kwargs)


def share_repo_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route repo file reads, ast.parse and the file lists of the checkers through the shared cache."""
    import check_blocked_literals
    import check_comments

    _UNPATCHED_TRACKED.setdefault("check_comments", check_comments.tracked_files)
    monkeypatch.setattr(Path, "read_text", _cached_read_text)
    monkeypatch.setattr(ast, "parse", _cached_parse)
    monkeypatch.setattr(check_comments, "tracked_files", tracked_paths)

    def blocked_tracked(root: Path) -> list[str]:
        names = _git_tracked() if root == REPO_ROOT else None
        return list(names) if names is not None else _original_blocked_tracked(root)

    _original_blocked_tracked = check_blocked_literals.tracked_files
    monkeypatch.setattr(check_blocked_literals, "tracked_files", blocked_tracked)
