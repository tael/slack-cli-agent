"""Checks for stray files that other tools leave beside a bot's own files."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import ClassVar

from .check import CheckResult, PreflightCheck, PreflightContext

#: macOS writes these AppleDouble sidecars when a volume that cannot store
#: extended attributes is copied to; each name is the original file's with this prefix.
APPLEDOUBLE_PREFIX = "._"
#: How many leftovers the warning names; the rest are only counted.
_NAMED_LIMIT = 5


def _leftovers(directory: Path) -> Iterator[Path]:
    """Direct children only: state directories can hold large work trees."""
    try:
        children = sorted(directory.iterdir())
    except OSError:
        return
    for child in children:
        if child.name.startswith(APPLEDOUBLE_PREFIX):
            yield child


class AppleDoubleLeftoverCheck(PreflightCheck):
    """Warns about macOS `._*` sidecar files in the bot's state and profile directories.

    They are never read by the bot, but a directory scan that treats every
    entry as a profile, skill or channel file trips over them. Only reported:
    deleting files from an operator's directory is the operator's call.
    `fatal=False`: a leftover does not stop a bot from running.
    """

    name: ClassVar[str] = "appledouble_leftovers"

    def run(self, ctx: PreflightContext) -> CheckResult:
        profile = ctx.profile
        directories = [profile.state_dir]
        if profile.source_file is not None:
            directories.append(profile.source_file.parent)
        found = [path for directory in dict.fromkeys(directories) for path in _leftovers(directory)]
        if not found:
            return CheckResult(ok=True, detail="`._` 찌꺼기 파일 없음")
        named = ", ".join(str(path) for path in found[:_NAMED_LIMIT])
        extra = len(found) - _NAMED_LIMIT
        tail = f" 외 {extra}건" if extra > 0 else ""
        return CheckResult(
            ok=False,
            detail=f"macOS `._` 찌꺼기 {len(found)}건 : {named}{tail} - 직접 지운다",
            fatal=False,
        )
