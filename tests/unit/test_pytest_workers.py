import sys
from pathlib import Path

import pytest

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


MACHINES = [(16, 64000), (8, 16000), (2, 4096), (32, 2048), (1, 100), (4, None)]


@pytest.mark.parametrize(("cores", "memory_mb"), MACHINES)
@pytest.mark.parametrize("runs", [1, 2, 3, 4, 5, 7, 12, 13])
def test_all_runs_together_stay_within_the_single_run_count(cores: int, memory_mb: int | None, runs: int) -> None:
    alone = pw.worker_count(cores, memory_mb)
    each = pw.worker_count(cores, memory_mb, runs)
    assert each == max(alone // runs, 1)
    # A run cannot test with no process, so only more runs than the single-run count can exceed it.
    assert each * runs <= max(alone, runs)


@pytest.mark.parametrize(
    ("value", "runs"), [(None, 1), ("", 1), ("1", 1), ("3", 3), (" 2 ", 2), ("0", 1), ("-2", 1), ("two", 1)]
)
def test_the_run_count_comes_from_the_environment(value: str | None, runs: int) -> None:
    env = {} if value is None else {"SCA_CONCURRENT_RUNS": value}
    assert pw.concurrent_runs(env) == runs


def test_the_command_divides_by_the_run_count(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("os.cpu_count", lambda: 16)
    monkeypatch.setattr(pw, "total_memory_mb", lambda: 64000)
    monkeypatch.delenv("SCA_CONCURRENT_RUNS", raising=False)
    pw.main()
    monkeypatch.setenv("SCA_CONCURRENT_RUNS", "3")
    pw.main()
    assert capsys.readouterr().out.split() == ["12", "4"]
