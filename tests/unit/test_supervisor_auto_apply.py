"""The supervisor requests a restart on its own when the installed code changes.

It watches the installed HEAD and writes apply-request only after a clean change on main.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.reliability.restart import ApplyRequest
from slack_cli_agent.reliability.supervisor import ApplySupervisor, install_root

OLD = "a" * 40
NEW = "b" * 40


class fake_git:
    def __init__(self) -> None:
        self.head: str | None = OLD
        self.branch = "main"
        self.dirty = ""

    def __call__(self, args: list[str]) -> str | None:
        if self.head is None:
            return None
        if args == ["rev-parse", "HEAD"]:
            return self.head
        if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
            return self.branch
        if args[0] == "status":
            return self.dirty
        raise AssertionError(args)


def supervisor(tmp_path: Path, git: fake_git, **kw: object) -> ApplySupervisor:
    args: dict[str, object] = {
        "request_path": tmp_path / "apply-request",
        "running_path": tmp_path / "apply-running",
        "services": [],
        "kickstart": lambda label: True,
        "alive": lambda pid: False,
        "notify": lambda text: None,
        "now": lambda: 5000.0,
        "install_dir": tmp_path,
        "git": git,
        "install_check_sec": 0,
    }
    args.update(kw)
    return ApplySupervisor(**args)  # type: ignore[arg-type]


def test_changed_head_writes_request_and_updates_baseline(tmp_path: Path) -> None:
    git = fake_git()
    sup = supervisor(tmp_path, git)
    sup.tick()
    assert not (tmp_path / "apply-request").exists()
    git.head = NEW
    sup.tick()
    request = ApplyRequest.parse((tmp_path / "apply-request").read_text())
    assert request is not None
    assert request.note == "설치본 갱신 aaaaaaa -> bbbbbbb"
    (tmp_path / "apply-request").unlink()
    sup.tick()
    assert not (tmp_path / "apply-request").exists()


def test_does_not_write_and_sets_baseline_if_branch_is_not_main(tmp_path: Path) -> None:
    git = fake_git()
    sup = supervisor(tmp_path, git)
    git.head, git.branch = NEW, "fix/x"
    sup.tick()
    assert not (tmp_path / "apply-request").exists()
    git.branch = "main"
    sup.tick()
    assert (tmp_path / "apply-request").exists()


def test_does_not_use_when_tracked_file_is_dirty(tmp_path: Path) -> None:
    git = fake_git()
    sup = supervisor(tmp_path, git)
    git.head, git.dirty = NEW, " M src/x.py"
    sup.tick()
    assert not (tmp_path / "apply-request").exists()


def test_not_used_if_request_or_execution_already_exists(tmp_path: Path) -> None:
    git = fake_git()
    sup = supervisor(tmp_path, git, now=lambda: 0.0)
    (tmp_path / "apply-running").write_text("0\nC1:1.2\n턴이 쓴 요청\n")
    git.head = NEW
    sup.tick()
    assert not (tmp_path / "apply-request").exists()
    assert "턴이 쓴 요청" in (tmp_path / "apply-running").read_text()

    (tmp_path / "apply-running").unlink()
    (tmp_path / "apply-request").write_text("0\nC1:1.2\n턴이 쓴 요청\n")
    git.head = "c" * 40
    sup.tick()
    assert "턴이 쓴 요청" in (tmp_path / "apply-request").read_text()


def test_config_off_means_not_writing(tmp_path: Path) -> None:
    git = fake_git()
    sup = supervisor(tmp_path, git, auto_apply=False)
    git.head = NEW
    sup.tick()
    assert not (tmp_path / "apply-request").exists()
    assert RuntimeSettings().supervisor_auto_apply is True


def test_missing_git_is_skipped_quietly(tmp_path: Path) -> None:
    git = fake_git()
    git.head = None
    sup = supervisor(tmp_path, git)
    assert sup.tick() is None
    assert not (tmp_path / "apply-request").exists()


def test_head_is_not_read_again_within_the_review_interval(tmp_path: Path) -> None:
    git = fake_git()
    clock = {"t": 5000.0}
    sup = supervisor(tmp_path, git, now=lambda: clock["t"], install_check_sec=60)
    git.head = NEW
    clock["t"] += 30
    sup.tick()
    assert not (tmp_path / "apply-request").exists()
    clock["t"] += 31
    sup.tick()
    assert (tmp_path / "apply-request").exists()


def test_install_root_found_only_when_package_is_inside_checkout(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    package = repo / "src" / "slack_cli_agent"
    package.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    assert install_root(package) == repo.resolve()

    stray = repo / "venv" / "site-packages" / "slack_cli_agent"
    stray.mkdir(parents=True)
    assert install_root(stray) is None
    assert install_root(tmp_path / "nowhere") is None


class FakeClock:
    def __init__(self, t: float = 5000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_with_in_progress_jobs_the_request_is_deferred_and_used_when_idle(tmp_path: Path) -> None:
    """Writing the request makes the worker stop picking up work and TERM cuts long turns, so write only when nothing
    is in flight.
    """
    git = fake_git()
    clock = FakeClock()
    running = {"n": 2}
    sup = supervisor(tmp_path, git, now=clock, inflight=lambda: running["n"])
    git.head = NEW
    sup.tick()
    assert not (tmp_path / "apply-request").exists()
    clock.t += 600
    sup.tick()
    assert not (tmp_path / "apply-request").exists()
    running["n"] = 0
    sup.tick()
    request = ApplyRequest.parse((tmp_path / "apply-request").read_text())
    assert request is not None
    assert request.note == "설치본 갱신 aaaaaaa -> bbbbbbb"


def test_idle_checked_every_round_regardless_of_head_relookup_interval(tmp_path: Path) -> None:
    git = fake_git()
    clock = FakeClock()
    running = {"n": 1}
    sup = supervisor(tmp_path, git, now=clock, inflight=lambda: running["n"], install_check_sec=60)
    git.head = NEW
    clock.t += 61
    sup.tick()
    assert not (tmp_path / "apply-request").exists()
    clock.t += 5
    running["n"] = 0
    sup.tick()
    assert (tmp_path / "apply-request").exists()


def test_exceeding_the_standby_upper_bound_it_writes_even_if_in_progress(tmp_path: Path) -> None:
    git = fake_git()
    clock = FakeClock()
    sup = supervisor(tmp_path, git, now=clock, inflight=lambda: 1, idle_max_wait_sec=1800)
    git.head = NEW
    sup.tick()
    clock.t += 1799
    sup.tick()
    assert not (tmp_path / "apply-request").exists()
    clock.t += 1
    sup.tick()
    request = ApplyRequest.parse((tmp_path / "apply-request").read_text())
    assert request is not None
    assert request.note.startswith("설치본 갱신 aaaaaaa -> bbbbbbb")
    assert "대기 상한" in request.note


def test_treats_as_in_progress_when_job_count_lookup_fails(tmp_path: Path) -> None:
    def failure() -> int:
        raise RuntimeError("조회 실패")

    git = fake_git()
    clock = FakeClock()
    sup = supervisor(tmp_path, git, now=clock, inflight=failure, idle_max_wait_sec=100)
    git.head = NEW
    sup.tick()
    assert not (tmp_path / "apply-request").exists()
    clock.t += 100
    sup.tick()
    assert (tmp_path / "apply-request").exists()


def test_does_not_write_if_main_is_left_while_waiting(tmp_path: Path) -> None:
    git = fake_git()
    clock = FakeClock()
    running = {"n": 1}
    sup = supervisor(tmp_path, git, now=clock, inflight=lambda: running["n"], install_check_sec=60)
    git.head = NEW
    clock.t += 61
    sup.tick()
    git.branch = "fix/x"
    running["n"] = 0
    clock.t += 5
    sup.tick()
    assert not (tmp_path / "apply-request").exists()


def test_does_not_touch_request_written_by_turn_while_waiting(tmp_path: Path) -> None:
    git = fake_git()
    clock = FakeClock()
    running = {"n": 1}
    sup = supervisor(tmp_path, git, now=clock, inflight=lambda: running["n"])
    git.head = NEW
    sup.tick()
    (tmp_path / "apply-request").write_text(f"{int(clock.t)}\nC1:1.2\n턴이 쓴 요청\n")
    running["n"] = 0
    sup.tick()
    assert "턴이 쓴 요청" in (tmp_path / "apply-request").read_text()
    (tmp_path / "apply-request").unlink()
    sup.tick()
    assert not (tmp_path / "apply-request").exists()


def test_standby_withdrawn_when_head_returns_to_baseline(tmp_path: Path) -> None:
    git = fake_git()
    clock = FakeClock()
    running = {"n": 1}
    sup = supervisor(tmp_path, git, now=clock, inflight=lambda: running["n"])
    git.head = NEW
    sup.tick()
    git.head = OLD
    running["n"] = 0
    sup.tick()
    assert not (tmp_path / "apply-request").exists()


def test_the_standby_upper_bound_default_value_is_600_seconds() -> None:
    assert RuntimeSettings().restart_idle_max_wait_sec == 600


def test_in_progress_jobs_count_only_running_ones_with_a_live_heartbeat(tmp_path: Path) -> None:
    import sqlite3

    from slack_cli_agent.reliability.supervisor import running_jobs
    from slack_cli_agent.storage.database import Database

    db = tmp_path / "state.db"
    assert running_jobs(db, now=1000.0, stale_sec=15) == 0
    Database(db).migrate()
    conn = sqlite3.connect(db)
    rows = [
        ("1.1", "RUNNING", 995.0),
        ("1.2", "RUNNING", 900.0),
        ("1.3", "QUEUED", None),
        ("1.4", "COMPLETED", 999.0),
    ]
    for ts, status, beat in rows:
        conn.execute(
            "INSERT INTO jobs (channel, thread_ts, message_ts, user_id, payload, status,"
            " created_at, heartbeat_ts) VALUES ('C1', ?, ?, 'U1', '{}', ?, 0, ?)",
            (ts, ts, status, beat),
        )
    conn.commit()
    conn.close()
    assert running_jobs(db, now=1000.0, stale_sec=15) == 1
