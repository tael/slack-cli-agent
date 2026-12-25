"""Default pytest worker count: bounded by cores and usable memory, shared between concurrent runs."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

CEILING = 12
MB_PER_WORKER = 1000
WORKERS_PER_CORE = 2
RUNS_ENV = "SCA_CONCURRENT_RUNS"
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


def concurrent_runs(env: Mapping[str, str]) -> int:
    """How many runs test on this machine at once; 1 unless a larger whole number is given."""
    try:
        return max(int(env.get(RUNS_ENV, "")), 1)
    except ValueError:
        return 1


def worker_count(cores: int, memory_mb: int | None, runs: int = 1) -> int:
    """One run's share of at most CEILING workers, fewer when cores or memory are short, never below one."""
    count = min(CEILING, max(cores, 1) * WORKERS_PER_CORE)
    if memory_mb is not None:
        count = min(count, memory_mb // MB_PER_WORKER)
    return max(count // runs, 1)


def main() -> int:
    print(worker_count(os.cpu_count() or 1, total_memory_mb(), concurrent_runs(os.environ)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
