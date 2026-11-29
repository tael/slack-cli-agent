"""Restart request supervision.

턴은 apply-request 표식만 쓴다. 감독은 launchd 가 샌드박스 밖에서 띄워
표식을 집고, 재기동하고, PID 가 바뀌었는지로 성공을 판정하고, 아무것도
안 돌면 되돌리고, 결과를 소유자 DM 으로 알린다.
"""

from __future__ import annotations

import os
from pathlib import Path

from slack_cli_agent.reliability.bootrecord import (
    BootRecord,
    read_boot_record,
    remove_boot_record,
    write_boot_record,
)
from slack_cli_agent.reliability.gitcheckout import head_and_dirty
from slack_cli_agent.reliability.supervisor import ApplySupervisor, Service


class 가짜환경:
    """시계, launchctl, 프로세스 생존을 한곳에서 흉내 낸다."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.t = 1000.0
        self.살아있음: set[str] = {"11", "21"}
        self.kick: list[str] = []
        self.dm: list[str] = []
        self.다음pid = 100
        self.교체함 = True
        self.되돌림 = 0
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
        self.살아있음.discard(old)
        if self.교체함:
            self.다음pid += 1
            service.pid_path.write_text(f"{self.다음pid}\n")
            self.살아있음.add(str(self.다음pid))
        else:
            service.pid_path.unlink(missing_ok=True)
        return True

    def rollback(self) -> bool:
        self.되돌림 += 1
        self.교체함 = True
        return True

    def supervisor(self, **kw: object) -> ApplySupervisor:
        args: dict[str, object] = {
            "request_path": self.root / "apply-request",
            "running_path": self.root / "apply-running",
            "services": self.services,
            "kickstart": self.kickstart,
            "alive": lambda pid: pid in self.살아있음,
            "notify": self.dm.append,
            "now": self.now,
            "sleep": self.sleep,
            "grace_sec": 15,
            "confirm_timeout_sec": 60,
        }
        args.update(kw)
        return ApplySupervisor(**args)  # type: ignore[arg-type]

    def 표식(self, age: float) -> Path:
        path = self.root / "apply-request"
        path.write_text(f"{int(self.t - age)}\nC1:111.2\n")
        os.utime(path, (self.t - age, self.t - age))
        return path


def test_유예_전의_표식은_집지_않는다(tmp_path: Path) -> None:
    env = 가짜환경(tmp_path)
    env.표식(age=5)
    assert env.supervisor().tick() is None
    assert (tmp_path / "apply-request").exists()
    assert env.kick == []


def test_표식을_집어_재기동하고_PID_교체로_완료를_알린다(tmp_path: Path) -> None:
    env = 가짜환경(tmp_path)
    env.표식(age=20)
    started = env.t
    assert env.supervisor().tick() == "restarted"
    assert env.kick == ["local.t.worker", "local.t.ingress"]
    assert not (tmp_path / "apply-request").exists()
    assert not (tmp_path / "apply-running").exists()
    assert len(env.dm) == 1 and "재기동 완료" in env.dm[0]
    assert "C1:111.2" in env.dm[0]
    assert env.t - started < 60


def test_PID가_그대로면_완료로_보지_않고_살아있으면_되돌리지_않는다(tmp_path: Path) -> None:
    env = 가짜환경(tmp_path)
    env.표식(age=20)

    def 무시(label: str) -> bool:
        env.kick.append(label)
        return True

    sup = env.supervisor(kickstart=무시, rollback=env.rollback)
    assert sup.tick() == "failed_running"
    assert env.되돌림 == 0
    assert "되돌리지 않았" in env.dm[0]


def test_아무것도_안_돌면_되돌리고_다시_띄운다(tmp_path: Path) -> None:
    env = 가짜환경(tmp_path)
    env.교체함 = False
    env.표식(age=20)
    assert env.supervisor(rollback=env.rollback).tick() == "rolled_back"
    assert env.되돌림 == 1
    assert env.kick.count("local.t.worker") == 2
    assert "되돌렸" in env.dm[0]


def test_되돌릴_수단이_없으면_그렇게_알린다(tmp_path: Path) -> None:
    env = 가짜환경(tmp_path)
    env.교체함 = False
    env.표식(age=20)
    assert env.supervisor().tick() == "failed_down"
    assert "되돌릴 수단이 없" in env.dm[0]


def test_진행_중_점검이_있으면_미룬다(tmp_path: Path) -> None:
    env = 가짜환경(tmp_path)
    env.표식(age=20)
    assert env.supervisor(busy=lambda: 2).tick() == "deferred"
    assert (tmp_path / "apply-request").exists()
    assert env.kick == []


def test_끊긴_실행은_TTL_뒤_다시_집는다(tmp_path: Path) -> None:
    import time

    env = 가짜환경(tmp_path)
    running = tmp_path / "apply-running"
    running.write_text(f"{int(env.t)}\n")
    # ctime 은 되돌릴 수 없어 시계를 앞으로 보낸다. 마지막 변경이 1000초 전이다.
    env.t = time.time() + 1000
    os.utime(running, (env.t - 10, env.t - 10))
    assert env.supervisor(run_ttl_sec=900).tick() is None
    os.utime(running, (env.t - 1000, env.t - 1000))
    assert env.supervisor(run_ttl_sec=900).tick() == "restarted"


def test_다른_감독이_먼저_옮긴_실행은_집지_않는다(tmp_path: Path) -> None:
    """마메치 watchdog 이 _due 와 _claim 사이에 apply-request 를 apply-running
    으로 옮기면, 그 파일은 남의 재기동이다. 집으면 한 요청으로 두 번 재기동한다.

    rename 은 mtime 을 그대로 두므로 오래 미뤄진 요청은 mtime 만 보면 TTL 을
    넘은 것처럼 보인다. 옮긴 시각은 ctime 에 남는다.
    """
    import time

    env = 가짜환경(tmp_path)
    env.t = time.time()
    env.표식(age=1000)

    def 그사이_옮김() -> int:
        os.replace(tmp_path / "apply-request", tmp_path / "apply-running")
        return 0

    assert env.supervisor(busy=그사이_옮김, run_ttl_sec=900).tick() is None
    assert env.kick == []
    assert (tmp_path / "apply-running").exists()


def test_재기동_중에_들어온_새_표식은_지우지_않는다(tmp_path: Path) -> None:
    env = 가짜환경(tmp_path)
    env.표식(age=20)
    원래 = env.kickstart

    def 중간에_새요청(label: str) -> bool:
        (tmp_path / "apply-request").write_text("9999\n")
        return 원래(label)

    assert env.supervisor(kickstart=중간에_새요청).tick() == "restarted"
    assert (tmp_path / "apply-request").exists()


def test_알림이_실패해도_감독은_계속한다(tmp_path: Path) -> None:
    env = 가짜환경(tmp_path)
    env.표식(age=20)

    def 터짐(text: str) -> None:
        raise RuntimeError("slack down")

    assert env.supervisor(notify=터짐).tick() == "restarted"
    assert not (tmp_path / "apply-running").exists()


def test_진행_중_점검을_센다(tmp_path: Path) -> None:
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
            ("진행", 1000.0),  # 오래된 행은 죽은 점검이다
        ]
        for i, (status, at) in enumerate(rows):
            conn.execute(
                "INSERT INTO reviews VALUES ('k', 'C', ?, ?, ?)",
                (str(i), at, json.dumps({"status": status})),
            )
        conn.execute("INSERT INTO reviews VALUES ('k', 'C', 'x', 4900, 'not json')")
    assert active_reviews(db, now=5000.0) == 1


def test_supervise_명령이_등록돼_있고_once_로_한_번_돈다(tmp_path: Path) -> None:
    import io
    import json

    from slack_cli_agent.cli import SlackCliAgent, SuperviseCommand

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

    class 가짜감독:
        def tick(self) -> str | None:
            calls.append("tick")
            return None

    cmd = SuperviseCommand(supervisor_factory=lambda profile, args: 가짜감독())
    out = io.StringIO()
    code = SlackCliAgent([cmd]).run(
        ["supervise", "--profile", "t", "--profile-dir", str(tmp_path), "--once"], out
    )
    assert code == 0
    assert calls == ["tick"]
    assert "할 일 없음" in out.getvalue()
    assert "supervise" in SlackCliAgent().command_names()


def test_kickstart가_예외를_내도_표식을_정리하고_실패를_알린다(tmp_path: Path) -> None:
    import subprocess

    env = 가짜환경(tmp_path)
    env.표식(age=20)

    def 멈춤(label: str) -> bool:
        env.kick.append(label)
        raise subprocess.TimeoutExpired(cmd="launchctl", timeout=420)

    assert env.supervisor(kickstart=멈춤).tick() == "failed_running"
    assert not (tmp_path / "apply-running").exists()
    assert len(env.dm) == 1 and "재기동 실패" in env.dm[0]


def test_launchctl_kickstart가_시간초과나_실행불가면_False를_돌린다(monkeypatch) -> None:
    import subprocess

    from slack_cli_agent import cli

    def 시간초과(*args: object, **kwargs: object) -> object:
        raise subprocess.TimeoutExpired(cmd="launchctl", timeout=420)

    def 없음(*args: object, **kwargs: object) -> object:
        raise FileNotFoundError("launchctl")

    monkeypatch.setattr(subprocess, "run", 시간초과)
    assert cli._kickstart("local.t.worker") is False
    monkeypatch.setattr(subprocess, "run", 없음)
    assert cli._kickstart("local.t.worker") is False


def test_되돌리기가_예외를_내도_표식을_정리하고_실패를_알린다(tmp_path: Path) -> None:
    env = 가짜환경(tmp_path)
    env.교체함 = False
    env.표식(age=20)

    def 없는_명령() -> bool:
        raise FileNotFoundError("rollback.sh")

    assert env.supervisor(rollback=없는_명령).tick() == "rollback_failed"
    assert not (tmp_path / "apply-running").exists()
    assert len(env.dm) == 1 and "되돌려도 기동하지 못했" in env.dm[0]


def test_되돌리기_명령이_시간초과나_실행불가면_False를_돌린다(monkeypatch) -> None:
    import subprocess

    from slack_cli_agent import cli

    받은: dict[str, object] = {}

    def 시간초과(*args: object, **kwargs: object) -> object:
        받은.update(kwargs)
        raise subprocess.TimeoutExpired(cmd="rollback.sh", timeout=1)

    def 없음(*args: object, **kwargs: object) -> object:
        raise FileNotFoundError("rollback.sh")

    monkeypatch.setattr(subprocess, "run", 시간초과)
    assert cli._run_rollback(["rollback.sh"]) is False
    assert isinstance(받은.get("timeout"), (int, float))
    monkeypatch.setattr(subprocess, "run", 없음)
    assert cli._run_rollback(["rollback.sh"]) is False


HEAD_A = "a" * 40
HEAD_B = "b" * 40


class 스레드환경(가짜환경):
    """kickstart 직후 새 프로세스가 기동 기록을 남기는 것까지 흉내 낸다."""

    def __init__(self, root: Path, *, 기동_head: str = HEAD_A, dirty: bool = False) -> None:
        super().__init__(root)
        self.기동_head = 기동_head
        self.dirty = dirty
        self.기록_남김 = True
        self.스레드: list[tuple[str, str, str]] = []
        self.services = [
            Service(s.label, s.pid_path, root / f"{s.pid_path.stem}.boot.json") for s in self.services
        ]

    def kickstart(self, label: str) -> bool:
        ok = super().kickstart(label)
        service = next(s for s in self.services if s.label == label)
        if self.기록_남김 and service.boot_path is not None and service.pid_path.exists():
            write_boot_record(
                service.boot_path,
                BootRecord(
                    pid=int(service.pid_path.read_text().strip()),
                    started_at=self.t, head=self.기동_head, dirty=self.dirty,
                ),
            )
        return ok

    def 스레드_감독(self, 설치_head: str = HEAD_A, **kw: object) -> ApplySupervisor:
        def git(args: list[str]) -> str | None:
            if args[:1] == ["rev-parse"]:
                return 설치_head
            return ""

        args: dict[str, object] = {
            "install_dir": self.root,
            "auto_apply": False,
            "git": git,
            "notify_thread": lambda c, t, x: self.스레드.append((c, t, x)),
        }
        args.update(kw)
        return self.supervisor(**args)


def test_기동_기록을_쓰고_읽고_자기_것만_지운다(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "worker.boot.json"
    record = BootRecord(pid=7, started_at=12.5, head=HEAD_A, dirty=True)
    write_boot_record(path, record)
    assert read_boot_record(path) == record
    assert not list(path.parent.glob("*.tmp"))
    remove_boot_record(path, 8)
    assert path.exists()
    remove_boot_record(path, 7)
    assert not path.exists()


def test_기동_기록이_없거나_깨졌으면_None이다(tmp_path: Path) -> None:
    assert read_boot_record(tmp_path / "none.json") is None
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    assert read_boot_record(broken) is None
    broken.write_text('{"pid": "x"}')
    assert read_boot_record(broken) is None


def test_head_and_dirty는_git을_못_쓰면_빈_값이다() -> None:
    assert head_and_dirty(lambda args: None) == ("", False)

    def git(args: list[str]) -> str | None:
        return HEAD_A if args[0] == "rev-parse" else " M a.py"

    assert head_and_dirty(git) == (HEAD_A, True)


def test_HEAD가_모두_일치하면_적용_커밋을_알린다(tmp_path: Path) -> None:
    env = 스레드환경(tmp_path)
    env.표식(age=20)
    assert env.스레드_감독().tick() == "restarted"
    assert "적용 커밋 : aaaaaaa" in env.dm[0]
    assert "작업 트리 변경" not in env.dm[0]


def test_기동_기록이_dirty면_작업_트리_변경을_덧붙인다(tmp_path: Path) -> None:
    env = 스레드환경(tmp_path, dirty=True)
    env.표식(age=20)
    env.스레드_감독().tick()
    assert "적용 커밋 : aaaaaaa (작업 트리 변경 있음)" in env.스레드[0][2]


def test_기동한_HEAD가_다르면_불일치로_알리고_경고를_남긴다(tmp_path: Path, caplog) -> None:
    env = 스레드환경(tmp_path, 기동_head=HEAD_B)
    env.표식(age=20)
    with caplog.at_level("WARNING"):
        assert env.스레드_감독().tick() == "restarted"
    assert "적용 커밋 불일치 : 기대 aaaaaaa, 기동 worker=bbbbbbb, ingress=bbbbbbb" in env.스레드[0][2]
    assert "기동 커밋 불일치" in caplog.text


def test_기록이_없거나_HEAD를_모르면_확인_불가로_알린다(tmp_path: Path) -> None:
    env = 스레드환경(tmp_path)
    env.기록_남김 = False
    env.표식(age=20)
    env.스레드_감독().tick()
    assert "적용 커밋 확인 불가 : worker 기동 기록 없음" in env.스레드[0][2]

    (tmp_path / "b").mkdir()
    env2 = 스레드환경(tmp_path / "b")
    env2.표식(age=20)
    env2.supervisor(notify_thread=lambda c, t, x: env2.스레드.append((c, t, x))).tick()
    assert "적용 커밋 확인 불가 : 설치본 HEAD 를 알 수 없음" in env2.스레드[0][2]


def test_기록의_PID가_현재와_다르면_확인_불가로_본다(tmp_path: Path) -> None:
    env = 스레드환경(tmp_path)
    원래 = env.kickstart

    def 낡은_기록(label: str) -> bool:
        ok = 원래(label)
        service = next(s for s in env.services if s.label == label)
        assert service.boot_path is not None
        write_boot_record(service.boot_path, BootRecord(pid=1, started_at=1.0, head=HEAD_A))
        return ok

    env.표식(age=20)
    env.스레드_감독(kickstart=낡은_기록).tick()
    assert "확인 불가 : worker 기동 기록이 현재 PID 와 다름" in env.스레드[0][2]


def test_auto_apply가_꺼져도_반영_확인은_돈다(tmp_path: Path) -> None:
    env = 스레드환경(tmp_path)
    env.표식(age=20)
    env.스레드_감독(auto_apply=False).tick()
    assert "적용 커밋 : aaaaaaa" in env.스레드[0][2]


def test_요청_스레드에_결과를_올리고_note는_싣지_않는다(tmp_path: Path) -> None:
    env = 스레드환경(tmp_path)
    path = env.표식(age=20)
    path.write_text(f"{int(env.t - 20)}\nC1:111.2\n비밀 변경 내용\n")
    os.utime(path, (env.t - 20, env.t - 20))
    env.스레드_감독().tick()
    assert len(env.스레드) == 1
    channel, thread_ts, text = env.스레드[0]
    assert (channel, thread_ts) == ("C1", "111.2")
    assert "재기동 완료" in text and "적용 커밋 : aaaaaaa" in text
    assert "비밀 변경 내용" not in text
    assert "비밀 변경 내용" in env.dm[0]


def test_마커에_요청자가_없으면_스레드에_올리지_않는다(tmp_path: Path) -> None:
    env = 스레드환경(tmp_path)
    (tmp_path / "apply-request").write_text(f"{int(env.t - 20)}\n")
    os.utime(tmp_path / "apply-request", (env.t - 20, env.t - 20))
    env.스레드_감독().tick()
    assert env.스레드 == []


def test_되돌린_결과는_스레드에서_변경_미적용으로_구분한다(tmp_path: Path) -> None:
    env = 스레드환경(tmp_path)
    env.교체함 = False
    env.표식(age=20)
    assert env.스레드_감독(rollback=env.rollback).tick() == "rolled_back"
    assert "요청한 변경은 적용되지 않았습니다" in env.스레드[-1][2]


def test_admin_알림이_실패해도_스레드에는_올린다(tmp_path: Path) -> None:
    env = 스레드환경(tmp_path)
    env.표식(age=20)

    def 터짐(text: str) -> None:
        raise RuntimeError("admin down")

    env.스레드_감독(notify=터짐).tick()
    assert len(env.스레드) == 1


def test_스레드_알림이_실패해도_admin에는_올린다(tmp_path: Path) -> None:
    env = 스레드환경(tmp_path)
    env.표식(age=20)

    def 터짐(channel: str, ts: str, text: str) -> None:
        raise RuntimeError("thread down")

    assert env.스레드_감독(notify_thread=터짐).tick() == "restarted"
    assert len(env.dm) == 1


def test_점검_때문에_미루면_요청_스레드에_한_번만_알린다(tmp_path: Path) -> None:
    env = 스레드환경(tmp_path)
    env.표식(age=20)
    감독 = env.스레드_감독(busy=lambda: 1)
    for _ in range(3):
        assert 감독.tick() == "deferred"
    assert len(env.스레드) == 1
    assert env.스레드[0][:2] == ("C1", "111.2")
    assert "점검이 진행 중이라 재기동을 미뤘습니다" in env.스레드[0][2]


def test_재기동_뒤_baseline이_올라가_같은_커밋으로_다시_요청하지_않는다(tmp_path: Path) -> None:
    from slack_cli_agent.reliability.supervisor import _PendingUpdate

    env = 스레드환경(tmp_path, 기동_head=HEAD_B)
    감독 = env.스레드_감독(설치_head=HEAD_B, install_check_sec=10)
    # 대기 중인 갱신이 있는 채로 표식이 먼저 처리된 상황.
    감독._baseline = HEAD_A
    감독._update = _PendingUpdate(head=HEAD_B, since=env.t)
    assert 감독._apply() == "restarted"
    assert 감독._baseline == HEAD_B
    assert 감독._update is None
