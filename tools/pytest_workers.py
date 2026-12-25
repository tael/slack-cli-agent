"""Default pytest worker count for this machine: bounded by cores and by usable memory."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

CEILING = 12
MB_PER_WORKER = 1000
WORKERS_PER_CORE = 2
CGROUP_LIMITS = (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"))
MEMINFO = Path("/proc/meminfo")


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def total_memory_mb(meminfo: Path = MEMINFO, cgroups: tuple[Path, ...] = CGROUP_LIMITS) -> int | None:
    """Physical memory, lowered to the container limit when there is one; None when unknown."""
    sizes: list[int] = []
    try:
        for line in meminfo.read_text().splitlines():
            if line.startswith("MemTotal:"):
                sizes.append(int(line.split()[1]) // 1024)
    except (OSError, ValueError, IndexError):
        pass
    if not sizes and sys.platform == "darwin":
        done = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, check=False)
        if done.stdout.strip().isdigit():
            sizes.append(int(done.stdout) // (1024 * 1024))
    # An unlimited cgroup reads as "max" or a value near 2**63, which the physical size undercuts.
    sizes += [limit // (1024 * 1024) for path in cgroups if (limit := _read_int(path)) is not None]
    return min(sizes) if sizes else None


def worker_count(cores: int, memory_mb: int | None) -> int:
    """At most CEILING; fewer when cores or memory are short, never fewer than one."""
    count = min(CEILING, max(cores, 1) * WORKERS_PER_CORE)
    if memory_mb is not None:
        count = min(count, memory_mb // MB_PER_WORKER)
    return max(count, 1)


def main() -> int:
    print(worker_count(os.cpu_count() or 1, total_memory_mb()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
