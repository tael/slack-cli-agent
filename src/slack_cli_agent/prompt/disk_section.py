"""The note that tells a turn the work disk is nearly full."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

from .sections import CompositionContext, PromptSection

GIB = 1024**3
#: Below this a few parallel toolchain installs or builds can fill the disk.
LOW_DISK_BYTES = 8 * GIB


class DiskSpaceSection(PromptSection):
    """Free space of the work directory's disk, given only when it is low.

    The turn is not refused and nothing is deleted; it just learns about the shortage
    before it starts a large install or build.
    """

    def __init__(
        self,
        work_root: Path,
        *,
        threshold: int = LOW_DISK_BYTES,
        free_bytes: Callable[[Path], int] | None = None,
    ) -> None:
        self._root = work_root
        self._threshold = threshold
        self._free_bytes = free_bytes or _free_bytes

    def _free(self) -> int | None:
        try:
            return self._free_bytes(self._root)
        except OSError:
            return None

    def applies_to(self, ctx: CompositionContext) -> bool:
        if ctx.aside or ctx.turn_reads_only:
            return False
        free = self._free()
        return free is not None and free < self._threshold

    def render(self, ctx: CompositionContext) -> str:
        free = self._free() or 0
        return (
            "\n\n작업 디렉터리가 있는 디스크의 남은 용량이 "
            f"{free / GIB:.1f}GiB 로 적다.\n"
            "- 도구 체인 설치, 의존성 설치, 큰 빌드를 시작하기 전에 `df -h` 로 남은 용량을 확인한다\n"
            "- 병렬 턴이 같은 디스크를 함께 쓰므로, 필요한 크기가 남은 용량의 절반을 넘으면 "
            "시작하지 않고 그 사실을 알린다\n"
        )


def _free_bytes(path: Path) -> int:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free
