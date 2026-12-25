"""Whole-file replacement and a cross-process lock for small state files."""

from __future__ import annotations

import contextlib
import fcntl
import os
import secrets
from collections.abc import Iterator
from pathlib import Path


def write_text_atomic(
    path: Path, text: str, *, mode: int = 0o600, parents: bool = True,
    owner: tuple[int, int] | None = None,
) -> None:
    """Writes beside the target and renames over it, so a reader sees the old
    file or the new one and never a partial write.

    The staging file is created with `mode` and the umask applies, so 0o666
    gives what Path.write_text gives. With `parents=False` a missing directory
    raises instead of being created. With `owner` (uid, gid) the staging file is
    handed to that owner before it is moved into place, so the target never
    appears under the writer's own identity."""
    if parents:
        path.parent.mkdir(parents=True, exist_ok=True)
    # A fixed staging name lets two writers interleave into one temp file.
    staging = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        if owner is not None:
            os.fchown(fd, *owner)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(staging, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(staging)
        raise


@contextlib.contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Exclusive flock on a sibling `.lock` file for a read-modify-write of path."""
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextlib.contextmanager
def try_file_lock(path: Path) -> Iterator[bool]:
    """Like file_lock, but yields False at once when another holder has the lock."""
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
