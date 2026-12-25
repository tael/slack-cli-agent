import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import pytest_workers as pw


def test_a_big_machine_keeps_the_current_twelve() -> None:
    assert pw.worker_count(cores=16, memory_mb=64000) == 12


def test_a_small_container_gets_fewer_workers() -> None:
    assert pw.worker_count(cores=2, memory_mb=4096) == 4
    assert pw.worker_count(cores=32, memory_mb=2048) == 2
    assert pw.worker_count(cores=1, memory_mb=100) == 1


def test_the_container_limit_wins_over_physical_memory(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       65536000 kB\n")
    limit = tmp_path / "memory.max"
    limit.write_text(str(2048 * 1024 * 1024))
    assert pw.total_memory_mb(meminfo, (limit,)) == 2048
    limit.write_text("max\n")
    assert pw.total_memory_mb(meminfo, (limit,)) == 64000
