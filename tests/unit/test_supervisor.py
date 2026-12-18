"""Restart request supervision.

A turn writes only the apply-request marker. The supervisor, started by launchd outside the
sandbox, picks up the marker, restarts, judges success by whether the PID changed, rolls back
if nothing runs, and reports the result to the owner by DM.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

from slack_cli_agent.reliability.bootrecord import (
    BootRecord,
    read_boot_record,
    remove_boot_record,
    write_boot_record,
)
from slack_cli_agent.reliability.deploytarget import DeployTarget, read_deploy_target
from slack_cli_agent.reliability.gitcheckout import head_and_dirty
from slack_cli_agent.reliability.supervisor import ApplySupervisor, Service


class fake_env:

    def __init__(self, root: Path) -> None:
        self.root = root
        self.t = 1000.0
        self.aliveness: set[str] = {"11", "21"}
        self.kick: list[str] = []
        self.dm: list[str] = []
        self.next_pid = 100
        self.replaced = True
        self.reverted = 0
        self.services = [
            Service("local.t.worker", root / "worker.pid"),
            Service("local.t.ingress", root / "ingress.pid"),
        ]
        self.services[0].pid_path.write_text("11\n")
        self.services[1].pid_path.write_text("21\n")

    def now(self) -> float:
        return self.t

    def sleep(self, sec: float) -> None:
        self.t += sec

    def kickstart(self, label: str) -> bool:
        self.kick.append(label)
        service = next(s for s in self.services if s.label == label)
        old = service.pid_path.read_text().strip() if service.pid_path.exists() else ""
        self.aliveness.discard(old)
        if self.replaced:
            self.next_pid += 1
            service.pid_path.write_text(f"{self.next_pid}\n")
            self.aliveness.add(str(self.next_pid))
        else:
            service.pid_path.unlink(missing_ok=True)
        return True

    def rollback(self) -> bool:
        self.reverted += 1
        self.replaced = True
        return True

    def supervisor(self, **kw: object) -> ApplySupervisor:
        args: dict[str, object] = {
            "request_path": self.root / "apply-request",
            "running_path": self.root / "apply-running",
            "services": self.services,
            "kickstart": self.kickstart,
            "alive": lambda pid: pid in self.aliveness,
            "notify": self.dm.append,
            "now": self.now,
            "sleep": self.sleep,
            "grace_sec": 15,
            "confirm_timeout_sec": 60,
        }
        args.update(kw)
        return ApplySupervisor(**args)  # type: ignore[arg-type]

    def marker(self, age: float) -> Path:
        path = self.root / "apply-request"
        path.write_text(f"{int(self.t - age)}\nC1:111.2\n")
        os.utime(path, (self.t - age, self.t - age))
        return path


def test_marker_before_grace_is_not_picked_up(tmp_path: Path) -> None:
    env = fake_env(tmp_path)
    env.marker(age=5)
    assert env.supervisor().tick() is None
    assert (tmp_path / "apply-request").exists()
    assert env.kick == []


def test_picks_the_marker_restarts_and_reports_completion_by_pid_swap(tmp_path: Path) -> None:
    env = fake_env(tmp_path)
    env.marker(age=20)
    started = env.t
    assert env.supervisor().tick() == "restarted"
    assert env.kick == ["local.t.worker", "local.t.ingress"]
    assert not (tmp_path / "apply-request").exists()
    assert not (tmp_path / "apply-running").exists()
    assert len(env.dm) == 1 and "재기동 완료" in env.dm[0]
    assert "C1:111.2" in env.dm[0]
    assert env.t - started < 60


def test_unchanged_pid_not_done_and_not_reverted_if_alive(tmp_path: Path) -> None:
    env = fake_env(tmp_path)
    env.marker(age=20)

    def ignored(label: str) -> bool:
        env.kick.append(label)
        return True

    sup = env.supervisor(kickstart=ignored, rollback=env.rollback)
    assert sup.tick() == "failed_running"
    assert env.reverted == 0
    assert "되돌리지 않았" in env.dm[0]


def test_nothing_running_rolls_back_and_starts_again(tmp_path: Path) -> None:
    env = fake_env(tmp_path)
    env.replaced = False
    env.marker(age=20)
    assert env.supervisor(rollback=env.rollback).tick() == "rolled_back"
    assert env.reverted == 1
    assert env.kick.count("local.t.worker") == 2
    assert "되돌렸" in env.dm[0]


def test_says_so_if_there_is_no_means_of_reverting(tmp_path: Path) -> None:
    env = fake_env(tmp_path)
    env.replaced = False
    env.marker(age=20)
    assert env.supervisor().tick() == "failed_down"
    assert "되돌릴 수단이 없" in env.dm[0]


def test_with_an_in_progress_review_it_is_deferred(tmp_path: Path) -> None:
    env = fake_env(tmp_path)
    env.marker(age=20)
    assert env.supervisor(busy=lambda: 2).tick() == "deferred"
    assert (tmp_path / "apply-request").exists()
    assert env.kick == []


def test_an_interrupted_execution_is_picked_up_again_after_the_ttl(tmp_path: Path) -> None:
    import time

    env = fake_env(tmp_path)
    running = tmp_path / "apply-running"
    running.write_text(f"{int(env.t)}\n")
    env.t = time.time() + 1000
    os.utime(running, (env.t - 10, env.t - 10))
    assert env.supervisor(run_ttl_sec=900).tick() is None
    os.utime(running, (env.t - 1000, env.t - 1000))
    assert env.supervisor(run_ttl_sec=900).tick() == "restarted"


def test_an_execution_already_moved_by_another_supervisor_is_not_picked_up(tmp_path: Path) -> None:
    import time

    env = fake_env(tmp_path)
    env.t = time.time()
    env.marker(age=1000)

    def moved_in_between() -> int:
        os.replace(tmp_path / "apply-request", tmp_path / "apply-running")
        return 0

    assert env.supervisor(busy=moved_in_between, run_ttl_sec=900).tick() is None
    assert env.kick == []
    assert (tmp_path / "apply-running").exists()


def test_does_not_erase_new_marker_that_came_in_during_restart(tmp_path: Path) -> None:
    env = fake_env(tmp_path)
    env.marker(age=20)
    original = env.kickstart

    def new_request_midway(label: str) -> bool:
        (tmp_path / "apply-request").write_text("9999\n")
        return original(label)

    assert env.supervisor(kickstart=new_request_midway).tick() == "restarted"
    assert (tmp_path / "apply-request").exists()


def test_notification_failure_does_not_stop_supervision(tmp_path: Path) -> None:
    env = fake_env(tmp_path)
    env.marker(age=20)

    def raised(text: str) -> None:
        raise RuntimeError("slack down")

    assert env.supervisor(notify=raised).tick() == "restarted"
    assert not (tmp_path / "apply-running").exists()


def test_in_progress_reviews_are_counted(tmp_path: Path) -> None:
    import json
    import sqlite3

    from slack_cli_agent.reliability.supervisor import active_reviews

    db = tmp_path / "state.db"
    assert active_reviews(db, now=5000.0) == 0
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE reviews (kind TEXT, channel TEXT, target_ts TEXT, at REAL, result TEXT)"
        )
        rows = [
            ("진행", 4900.0),
            ("완료", 4900.0),
            ("진행", 1000.0),
        ]
        for i, (status, at) in enumerate(rows):
            conn.execute(
                "INSERT INTO reviews VALUES ('k', 'C', ?, ?, ?)",
                (str(i), at, json.dumps({"status": status})),
            )
        conn.execute("INSERT INTO reviews VALUES ('k', 'C', 'x', 4900, 'not json')")
    assert active_reviews(db, now=5000.0) == 1


def test_supervise_command_is_registered_and_runs_once_with_once(tmp_path: Path) -> None:
    import io
    import json

    from slack_cli_agent.cli import SlackCliAgent
    from slack_cli_agent.supervise_cli import SuperviseCommand

    (tmp_path / "t.json").write_text(
        json.dumps(
            {
                "name": "t",
                "state_dir": str(tmp_path / "s"),
                "owner_user_id": "U1",
                "primary_engine": {"type": "claude", "binary": "python3", "model": "m"},
            }
        ),
        encoding="utf-8",
    )
    calls: list[str] = []

    class fake_supervisor:
        def tick(self) -> str | None:
            calls.append("tick")
            return None

    cmd = SuperviseCommand(supervisor_factory=lambda profile, args: fake_supervisor())
    out = io.StringIO()
    code = SlackCliAgent([cmd]).run(
        ["supervise", "--profile", "t", "--profile-dir", str(tmp_path), "--once"], out
    )
    assert code == 0
    assert calls == ["tick"]
    assert "할 일 없음" in out.getvalue()
    assert "supervise" in SlackCliAgent().command_names()


def test_kickstart_exception_cleans_up_marker_and_reports_failure(tmp_path: Path) -> None:
    import subprocess

    env = fake_env(tmp_path)
    env.marker(age=20)

    def halt(label: str) -> bool:
        env.kick.append(label)
        raise subprocess.TimeoutExpired(cmd="launchctl", timeout=420)

    assert env.supervisor(kickstart=halt).tick() == "failed_running"
    assert not (tmp_path / "apply-running").exists()
    assert len(env.dm) == 1 and "재기동 실패" in env.dm[0]


def test_launchctl_kickstart_timeout_or_unexecutable_returns_false(monkeypatch) -> None:
    import subprocess

    from slack_cli_agent import supervise_cli

    def timeout(*args: object, **kwargs: object) -> object:
        raise subprocess.TimeoutExpired(cmd="launchctl", timeout=420)

    def absence(*args: object, **kwargs: object) -> object:
        raise FileNotFoundError("launchctl")

    monkeypatch.setattr(subprocess, "run", timeout)
    assert supervise_cli._kickstart("local.t.worker") is False
    monkeypatch.setattr(subprocess, "run", absence)
    assert supervise_cli._kickstart("local.t.worker") is False


def test_kickstart_uses_launchctl_on_macos(monkeypatch) -> None:
    import subprocess

    from slack_cli_agent import supervise_cli

    seen: list[list[str]] = []

    def record(argv: list[str], **kwargs: object) -> object:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", record)
    assert supervise_cli._kickstart("local.t.worker") is True
    assert seen[0][:2] == ["launchctl", "kickstart"]
    assert seen[0][-1].endswith("/local.t.worker")


def test_kickstart_uses_systemctl_off_macos(monkeypatch) -> None:
    import subprocess

    from slack_cli_agent import supervise_cli

    seen: list[list[str]] = []

    def record(argv: list[str], **kwargs: object) -> object:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(subprocess, "run", record)
    assert supervise_cli._kickstart("local.t.worker") is True
    assert seen[0] == ["systemctl", "restart", "local.t.worker.service"]


def test_kickstart_reports_failure_when_the_service_manager_is_absent(monkeypatch) -> None:
    import subprocess

    from slack_cli_agent import supervise_cli

    def absence(*args: object, **kwargs: object) -> object:
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(subprocess, "run", absence)
    assert supervise_cli._kickstart("local.t.worker") is False


def test_even_if_the_revert_raises_an_exception_the_marker_is_cleaned_up_and_failure_reported(tmp_path: Path) -> None:
    env = fake_env(tmp_path)
    env.replaced = False
    env.marker(age=20)

    def missing_command() -> bool:
        raise FileNotFoundError("rollback.sh")

    assert env.supervisor(rollback=missing_command).tick() == "rollback_failed"
    assert not (tmp_path / "apply-running").exists()
    assert len(env.dm) == 1 and "되돌려도 기동하지 못했" in env.dm[0]


def test_returns_false_if_the_revert_command_hits_a_timeout_or_is_unrunnable(monkeypatch) -> None:
    import subprocess

    from slack_cli_agent import supervise_cli

    received: dict[str, object] = {}

    def timeout(*args: object, **kwargs: object) -> object:
        received.update(kwargs)
        raise subprocess.TimeoutExpired(cmd="rollback.sh", timeout=1)

    def absence(*args: object, **kwargs: object) -> object:
        raise FileNotFoundError("rollback.sh")

    monkeypatch.setattr(subprocess, "run", timeout)
    assert supervise_cli._run_rollback(["rollback.sh"]) is False
    assert isinstance(received.get("timeout"), (int, float))
    monkeypatch.setattr(subprocess, "run", absence)
    assert supervise_cli._run_rollback(["rollback.sh"]) is False


HEAD_A = "a" * 40
HEAD_B = "b" * 40


class thread_env(fake_env):

    def __init__(self, root: Path, *, launch_head: str = HEAD_A, dirty: bool = False) -> None:
        super().__init__(root)
        self.launch_head = launch_head
        self.dirty = dirty
        self.record_left = True
        self.thread: list[tuple[str, str, str]] = []
        self.services = [
            Service(s.label, s.pid_path, root / f"{s.pid_path.stem}.boot.json") for s in self.services
        ]

    def kickstart(self, label: str) -> bool:
        ok = super().kickstart(label)
        service = next(s for s in self.services if s.label == label)
        if self.record_left and service.boot_path is not None and service.pid_path.exists():
            write_boot_record(
                service.boot_path,
                BootRecord(
                    pid=int(service.pid_path.read_text().strip()),
                    started_at=self.t, head=self.launch_head, dirty=self.dirty,
                ),
            )
        return ok

    def thread_supervisor(self, install_head: str = HEAD_A, **kw: object) -> ApplySupervisor:
        def git(args: list[str]) -> str | None:
            if args[:1] == ["rev-parse"]:
                return install_head
            return ""

        args: dict[str, object] = {
            "install_dir": self.root,
            "auto_apply": False,
            "git": git,
            "notify_thread": lambda c, t, x: self.thread.append((c, t, x)),
        }
        args.update(kw)
        return self.supervisor(**args)


def test_writes_and_reads_startup_record_and_removes_only_its_own(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "worker.boot.json"
    record = BootRecord(pid=7, started_at=12.5, head=HEAD_A, dirty=True)
    write_boot_record(path, record)
    assert read_boot_record(path) == record
    assert not list(path.parent.glob("*.tmp"))
    remove_boot_record(path, 8)
    assert path.exists()
    remove_boot_record(path, 7)
    assert not path.exists()


def test_startup_record_missing_or_broken_gives_none(tmp_path: Path) -> None:
    assert read_boot_record(tmp_path / "none.json") is None
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    assert read_boot_record(broken) is None
    broken.write_text('{"pid": "x"}')
    assert read_boot_record(broken) is None


def test_head_and_dirty_give_blank_value_when_git_is_unusable() -> None:
    assert head_and_dirty(lambda args: None) == ("", False)

    def git(args: list[str]) -> str | None:
        return HEAD_A if args[0] == "rev-parse" else " M a.py"

    assert head_and_dirty(git) == (HEAD_A, True)


def test_applied_commit_reported_when_all_heads_match(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    env.marker(age=20)
    assert env.thread_supervisor().tick() == "restarted"
    assert "적용 커밋 : aaaaaaa" in env.dm[0]
    assert "작업 트리 변경" not in env.dm[0]


def test_startup_record_dirty_appends_work_tree_changes(tmp_path: Path) -> None:
    env = thread_env(tmp_path, dirty=True)
    env.marker(age=20)
    env.thread_supervisor().tick()
    assert "적용 커밋 : aaaaaaa (작업 트리 변경 있음)" in env.thread[0][2]


def test_startup_head_differing_reports_mismatch_and_leaves_warning(tmp_path: Path, caplog) -> None:
    env = thread_env(tmp_path, launch_head=HEAD_B)
    env.marker(age=20)
    with caplog.at_level("WARNING"):
        assert env.thread_supervisor().tick() == "restarted"
    assert "적용 커밋 불일치 : 기대 aaaaaaa, 기동 worker=bbbbbbb, ingress=bbbbbbb" in env.thread[0][2]
    assert "기동 커밋 불일치" in caplog.text


def test_reports_unverifiable_when_record_missing_or_head_unknown(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    env.record_left = False
    env.marker(age=20)
    env.thread_supervisor().tick()
    assert "적용 커밋 확인 불가 : worker 기동 기록 없음" in env.thread[0][2]

    (tmp_path / "b").mkdir()
    env2 = thread_env(tmp_path / "b")
    env2.marker(age=20)
    env2.supervisor(notify_thread=lambda c, t, x: env2.thread.append((c, t, x))).tick()
    assert "적용 커밋 확인 불가 : 설치본 HEAD 를 알 수 없음" in env2.thread[0][2]


def test_record_pid_differing_from_current_counts_as_unverifiable(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    original = env.kickstart

    def stale_record(label: str) -> bool:
        ok = original(label)
        service = next(s for s in env.services if s.label == label)
        assert service.boot_path is not None
        write_boot_record(service.boot_path, BootRecord(pid=1, started_at=1.0, head=HEAD_A))
        return ok

    env.marker(age=20)
    env.thread_supervisor(kickstart=stale_record).tick()
    assert "확인 불가 : worker 기동 기록이 현재 PID 와 다름" in env.thread[0][2]


def test_apply_confirmation_runs_even_when_auto_apply_off(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    env.marker(age=20)
    env.thread_supervisor(auto_apply=False).tick()
    assert "적용 커밋 : aaaaaaa" in env.thread[0][2]


def test_posts_result_to_request_thread_without_note(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    path = env.marker(age=20)
    path.write_text(f"{int(env.t - 20)}\nC1:111.2\n비밀 변경 내용\n")
    os.utime(path, (env.t - 20, env.t - 20))
    env.thread_supervisor().tick()
    assert len(env.thread) == 1
    channel, thread_ts, text = env.thread[0]
    assert (channel, thread_ts) == ("C1", "111.2")
    assert "재기동 완료" in text and "적용 커밋 : aaaaaaa" in text
    assert "비밀 변경 내용" not in text
    assert "비밀 변경 내용" in env.dm[0]


def test_when_the_marker_has_no_requester_it_is_not_posted_to_the_thread(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    (tmp_path / "apply-request").write_text(f"{int(env.t - 20)}\n")
    os.utime(tmp_path / "apply-request", (env.t - 20, env.t - 20))
    env.thread_supervisor().tick()
    assert env.thread == []


def test_a_reverted_result_is_distinguished_in_the_thread_as_change_not_applied(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    env.replaced = False
    env.marker(age=20)
    assert env.thread_supervisor(rollback=env.rollback).tick() == "rolled_back"
    assert "요청한 변경은 적용되지 않았습니다" in env.thread[-1][2]


def test_admin_notification_failure_still_posts_to_thread(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    env.marker(age=20)

    def raised(text: str) -> None:
        raise RuntimeError("admin down")

    env.thread_supervisor(notify=raised).tick()
    assert len(env.thread) == 1


def test_admin_gets_post_even_if_thread_notification_fails(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    env.marker(age=20)

    def raised(channel: str, ts: str, text: str) -> None:
        raise RuntimeError("thread down")

    assert env.thread_supervisor(notify_thread=raised).tick() == "restarted"
    assert len(env.dm) == 1


class _SlackError(Exception):
    """Stands in for slack_sdk's SlackApiError: the error code lives in response["error"]."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"ok": False, "error": code}


def test_a_thread_this_bot_cannot_see_is_skipped_without_a_traceback(tmp_path: Path, caplog) -> None:
    env = thread_env(tmp_path)
    env.marker(age=20)

    def foreign(channel: str, ts: str, text: str) -> None:
        raise _SlackError("channel_not_found")

    with caplog.at_level(logging.WARNING, logger="slack_cli_agent.reliability.supervisor"):
        assert env.thread_supervisor(notify_thread=foreign).tick() == "restarted"
    assert len(env.dm) == 1
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("channel_not_found" in r.getMessage() for r in caplog.records)


def test_other_thread_failures_still_log_the_traceback(tmp_path: Path, caplog) -> None:
    env = thread_env(tmp_path)
    env.marker(age=20)

    def limited(channel: str, ts: str, text: str) -> None:
        raise _SlackError("ratelimited")

    with caplog.at_level(logging.WARNING, logger="slack_cli_agent.reliability.supervisor"):
        env.thread_supervisor(notify_thread=limited).tick()
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors and errors[0].exc_info


def test_deferring_because_of_a_review_notifies_the_request_thread_only_once(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    env.marker(age=20)
    supervisor = env.thread_supervisor(busy=lambda: 1)
    for _ in range(3):
        assert supervisor.tick() == "deferred"
    assert len(env.thread) == 1
    assert env.thread[0][:2] == ("C1", "111.2")
    assert "점검이 진행 중이라 재기동을 미뤘습니다" in env.thread[0][2]


def test_baseline_rises_after_restart_so_same_commit_is_not_requested_again(tmp_path: Path) -> None:
    from slack_cli_agent.reliability.supervisor import _PendingUpdate

    env = thread_env(tmp_path, launch_head=HEAD_B)
    supervisor = env.thread_supervisor(install_head=HEAD_B, install_check_sec=10)
    supervisor._baseline = HEAD_A
    supervisor._update = _PendingUpdate(head=HEAD_B, since=env.t)
    assert supervisor._apply() == "restarted"
    assert supervisor._baseline == HEAD_B
    assert supervisor._update is None


def _write_target(root: Path, head: str, source: str = "") -> Path:
    path = root / "deploy-target.json"
    path.write_text(json.dumps({"head": head, "source": source}), encoding="utf-8")
    return path


def test_booting_the_deploy_target_adds_no_warning(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    target = _write_target(tmp_path, HEAD_A, source="origin/dev")
    env.marker(age=20)
    assert env.thread_supervisor(deploy_target_path=target).tick() == "restarted"
    assert "적용 커밋 : aaaaaaa" in env.dm[0]
    assert "배포 대상" not in env.dm[0]
    assert "배포 대상" not in env.thread[0][2]


def test_booting_a_commit_behind_the_deploy_target_warns(tmp_path: Path, caplog) -> None:
    env = thread_env(tmp_path)
    target = _write_target(tmp_path, HEAD_B, source="origin/dev")
    env.marker(age=20)
    with caplog.at_level("WARNING"):
        assert env.thread_supervisor(deploy_target_path=target).tick() == "restarted"
    for text in (env.dm[0], env.thread[0][2]):
        assert "적용 커밋 : aaaaaaa" in text
        assert "경고 : 배포 대상 bbbbbbb (origin/dev) 과 다른 커밋이 떴습니다" in text
        assert "scripts/deploy.sh" in text
    assert "배포 대상 bbbbbbb" in caplog.text


def test_no_deploy_target_file_leaves_the_message_as_it_was(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    env.marker(age=20)
    env.thread_supervisor(deploy_target_path=tmp_path / "deploy-target.json").tick()
    assert "배포 대상" not in env.dm[0]


def test_unreadable_or_empty_deploy_target_is_read_as_none(tmp_path: Path) -> None:
    assert read_deploy_target(None) is None
    assert read_deploy_target(tmp_path / "none.json") is None
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    assert read_deploy_target(broken) is None
    broken.write_text('{"head": "   "}')
    assert read_deploy_target(broken) is None
    broken.write_text('{"head": "' + HEAD_A + '"}')
    assert read_deploy_target(broken) == DeployTarget(head=HEAD_A, source="")


def test_warning_is_cleared_between_passes(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    target = _write_target(tmp_path, HEAD_B)
    env.marker(age=20)
    supervisor = env.thread_supervisor(deploy_target_path=target)
    assert supervisor.tick() == "restarted"
    _write_target(tmp_path, HEAD_A)
    env.marker(age=20)
    assert supervisor.tick() == "restarted"
    assert "배포 대상" not in env.dm[1]


def _dev_git(main: str, origin: str = "") -> object:
    def git(args: list[str]) -> str | None:
        if args == ["rev-parse", "main"]:
            return main
        if args == ["rev-parse", "origin/main"]:
            return origin
        return ""

    return git


def test_trunk_ahead_of_the_booted_commit_warns(tmp_path: Path, caplog) -> None:
    env = thread_env(tmp_path)
    env.marker(age=20)
    with caplog.at_level("WARNING"):
        assert env.thread_supervisor(dev_git=_dev_git(HEAD_B)).tick() == "restarted"
    for text in (env.dm[0], env.thread[0][2]):
        assert "적용 커밋 : aaaaaaa" in text
        assert (
            "경고 : main bbbbbbb 와 다른 커밋 aaaaaaa 이 떴습니다."
            " scripts/deploy.sh 로 배포하세요"
        ) in text
    assert "경고 : main bbbbbbb" in caplog.text


def test_trunk_at_the_booted_commit_is_quiet(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    env.marker(age=20)
    assert env.thread_supervisor(dev_git=_dev_git(HEAD_A)).tick() == "restarted"
    assert "경고" not in env.dm[0]


def test_unreadable_main_falls_back_to_the_fetched_remote_trunk(tmp_path: Path, caplog) -> None:
    env = thread_env(tmp_path)
    env.marker(age=20)
    with caplog.at_level("INFO"):
        env.thread_supervisor(dev_git=_dev_git("", origin=HEAD_B)).tick()
    assert "경고 : origin/main bbbbbbb 와 다른 커밋 aaaaaaa" in env.dm[0]
    assert "마지막으로 받아 둔 origin/main 으로 비교한다" in caplog.text


def test_dev_checkout_that_cannot_be_read_warns_about_nothing(tmp_path: Path, caplog) -> None:
    env = thread_env(tmp_path)
    env.marker(age=20)
    with caplog.at_level("INFO"):
        env.thread_supervisor(dev_git=lambda args: None).tick()
    assert "경고" not in env.dm[0]
    assert "개발 체크아웃을 읽지 못해 main 비교를 건너뛴다" in caplog.text


def test_no_dev_checkout_configured_leaves_the_message_as_it_was(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    env.marker(age=20)
    env.thread_supervisor().tick()
    assert "경고" not in env.dm[0]


def test_both_warnings_can_appear_on_one_report(tmp_path: Path) -> None:
    env = thread_env(tmp_path)
    target = _write_target(tmp_path, HEAD_B, source="origin/main")
    env.marker(age=20)
    env.thread_supervisor(deploy_target_path=target, dev_git=_dev_git(HEAD_B)).tick()
    assert "경고 : 배포 대상 bbbbbbb" in env.dm[0]
    assert "경고 : main bbbbbbb 와 다른 커밋 aaaaaaa" in env.dm[0]
