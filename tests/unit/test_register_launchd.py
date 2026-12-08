"""The plist produced by the launchd registrar.

A `KeepAlive=true` service that fails to start restarts every ThrottleInterval
forever, turning a silent failure into a restart storm, so this condition must
exist before the startup gate.

The generator stays a shell script because it has deployment side effects
(bootout/bootstrap). The real shell runs with a fake launchctl and a temporary
HOME, and the resulting plist is checked structurally.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fake_exec import write_fake

REPO = Path(__file__).resolve().parents[2]
등록기 = REPO / "tools" / "register-launchd.sh"


@pytest.fixture
def 생성된plist(tmp_path: Path) -> dict[str, Any]:
    (tmp_path / "Library" / "LaunchAgents").mkdir(parents=True)
    (tmp_path / ".testbot").mkdir()

    # A real launchctl call would touch this machine's services; mask it with a fake.
    bin_dir = tmp_path / "가짜bin"
    bin_dir.mkdir()
    가짜 = bin_dir / "launchctl"
    # print exits 113 (no service) so a caller waiting for bootout to finish does not
    # stall here.
    write_fake(
        가짜,
        "#!/bin/bash\n"
        'echo "launchctl $*" >> "$HOME/launchctl.log"\n'
        '[ "$1" = print ] && exit 113\n'
        "exit 0\n"
    )

    결과 = subprocess.run(
        ["/bin/bash", str(등록기), "testbot"],
        capture_output=True,
        text=True,
        timeout=60,
        env=dict(
            os.environ,
            HOME=str(tmp_path),
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            REGISTER_SETTLE_SEC="0",
        ),
    )
    assert 결과.returncode == 0, 결과.stderr

    나온것 = {}
    for role in ("worker", "ingress"):
        path = tmp_path / "Library" / "LaunchAgents" / f"local.testbot.{role}.plist"
        assert path.is_file(), f"{role} plist 가 없다"
        # Check the structure, not a string grep; a malformed plist passes a grep.
        assert (
            subprocess.run(
                ["plutil", "-lint", str(path)], capture_output=True, check=False
            ).returncode
            == 0
        )
        나온것[role] = plistlib.loads(path.read_bytes())
    나온것["_home"] = str(tmp_path)  # type: ignore[assignment]
    return 나온것


class TestKeepAlive조건:
    @pytest.mark.parametrize("role", ["worker", "ingress"])
    def test_차단_표식이_없을_때만_살려_둔다(self, 생성된plist: dict[str, Any], role: str) -> None:
        home = 생성된plist["_home"]
        keep = 생성된plist[role]["KeepAlive"]
        # A bare true would restart even with the marker present; the condition itself must exist.
        assert isinstance(keep, dict), f"KeepAlive 가 아직 {keep!r} 이다"
        기대경로 = f"{home}/.testbot/preflight-blocked/{role}"
        assert keep["PathState"] == {기대경로: False}

    def test_역할마다_다른_표식을_본다(self, 생성된plist: dict[str, Any]) -> None:
        """If one marker is shared, blocking only ingress also stops the worker."""
        worker = set(생성된plist["worker"]["KeepAlive"]["PathState"])
        ingress = set(생성된plist["ingress"]["KeepAlive"]["PathState"])
        assert worker != ingress

    @pytest.mark.parametrize("role", ["worker", "ingress"])
    def test_표식_경로가_절대경로다(self, 생성된plist: dict[str, Any], role: str) -> None:
        """launchd resolves relative paths against its own base, so the condition would stay
        false forever and block nothing."""
        for 경로 in 생성된plist[role]["KeepAlive"]["PathState"]:
            assert 경로.startswith("/"), 경로


class Test기존설정유지:
    @pytest.mark.parametrize("role", ["worker", "ingress"])
    def test_역할을_인자로_넘긴다(self, 생성된plist: dict[str, Any], role: str) -> None:
        인자 = 생성된plist[role]["ProgramArguments"]
        assert 인자[-1] == role
        assert 인자[1].endswith("/.testbot/run.sh")

    @pytest.mark.parametrize("role", ["worker", "ingress"])
    def test_재기동_간격과_로그_자리가_그대로다(
        self, 생성된plist: dict[str, Any], role: str
    ) -> None:
        """This change alters only the KeepAlive condition. If anything else changed too, you
        could not tell what produced what."""
        plist = 생성된plist[role]
        assert plist["ThrottleInterval"] == 10
        assert plist["StandardErrorPath"].endswith(f"/logs/{role}.err.log")
        assert plist["StandardOutPath"].endswith(f"/logs/{role}.out.log")
        assert plist["WorkingDirectory"].endswith("/.testbot")


class Test재등록:
    """Re-registering with the marker in place leaves the bot down even with the fixed
    settings. When it is removed matters: clearing both up front revives the other role
    unintentionally if re-registration fails midway.
    """

    @staticmethod
    def _돌린다(tmp_path: Path) -> tuple[subprocess.CompletedProcess[str], Path]:
        """Run with a fake launchctl that records call order.

        Seeing only that the marker is gone cannot tell whether it was removed before
        bootstrap or the order was reversed, so the removal trace goes in the same record.
        """
        (tmp_path / "Library" / "LaunchAgents").mkdir(parents=True)
        표식자리 = tmp_path / ".testbot" / "preflight-blocked"
        표식자리.mkdir(parents=True)
        for role in ("worker", "ingress"):
            (표식자리 / role).write_text("옛 차단", encoding="utf-8")

        bin_dir = tmp_path / "가짜bin"
        bin_dir.mkdir()
        기록 = tmp_path / "호출.log"
        가짜 = bin_dir / "launchctl"
        write_fake(
            가짜,
            "#!/bin/bash\n"
            # At bootstrap time the role's marker must already be gone; record that fact as it
            # stands at call time.
            f'if [ "$1" = "bootstrap" ]; then\n'
            f'  role=$(basename "$3" .plist)\n'
            f"  role=${{role##*.}}\n"
            # Shell variable names must be ASCII; bash reads a Hangul name as a command.
            f'  if [ -f "{표식자리}/$role" ]; then state=표식있음; else state=표식없음; fi\n'
            f'  echo "bootstrap $role $state" >> "{기록}"\n'
            f"else\n"
            f'  echo "$1 $2" >> "{기록}"\n'
            f"fi\n"
            # print exits 113 (no service) so a caller waiting for bootout to finish does not
            # stall here.
            '[ "$1" = print ] && exit 113\n'
            "exit 0\n"
        )

        결과 = subprocess.run(
            ["/bin/bash", str(등록기), "testbot"],
            capture_output=True,
            text=True,
            timeout=60,
            env=dict(
                os.environ,
                HOME=str(tmp_path),
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                REGISTER_SETTLE_SEC="0",
            ),
        )
        return 결과, 기록

    def test_등록기가_성공으로_끝난다(self, tmp_path: Path) -> None:
        """Do not declare a pass from the side effects of a failed run."""
        결과, _ = self._돌린다(tmp_path)
        assert 결과.returncode == 0, 결과.stderr

    def test_bootstrap_시점에_그_역할의_표식이_이미_없다(self, tmp_path: Path) -> None:
        _, 기록 = self._돌린다(tmp_path)
        줄들 = [
            줄 for 줄 in 기록.read_text(encoding="utf-8").splitlines()
            if 줄.startswith("bootstrap")
        ]
        assert 줄들 == ["bootstrap ingress 표식없음", "bootstrap worker 표식없음"]

    def test_두_역할_모두_bootstrap_까지_간다(self, tmp_path: Path) -> None:
        _, 기록 = self._돌린다(tmp_path)
        본문 = 기록.read_text(encoding="utf-8")
        assert "bootstrap worker" in 본문
        assert "bootstrap ingress" in 본문


class Test기존서비스가_사라질_때까지_기다린다:
    """`bootout` is asynchronous.

    `bootstrap` with the same label while the process lingers fails with
    `5: Input/output error`, and the role is left missing from the domain.
    """

    def _돌린다(self, tmp_path: Path, *, 남아있는_횟수: int) -> subprocess.CompletedProcess[str]:
        (tmp_path / "Library" / "LaunchAgents").mkdir(parents=True)
        (tmp_path / ".testbot").mkdir()
        bin_dir = tmp_path / "가짜bin"
        bin_dir.mkdir()
        가짜 = bin_dir / "launchctl"
        # After bootout, print returns "still present" a few times; a bootstrap call in that
        # window is recorded and the test detects it.
        write_fake(
            가짜,
            f"""#!/bin/bash
LOG="$HOME/launchctl.log"
CNT="$HOME/print.count"
echo "$1" >> "$LOG"
case "$1" in
  print)
    n=$(cat "$CNT" 2>/dev/null || echo 0)
    echo $((n + 1)) > "$CNT"
    [ "$n" -lt {남아있는_횟수} ] && exit 0
    exit 113
    ;;
  bootout) echo 0 > "$CNT" ;;
esac
exit 0
"""
        )
        return subprocess.run(
            ["/bin/bash", str(등록기), "testbot"],
            capture_output=True,
            text=True,
            timeout=60,
            env=dict(
                os.environ,
                HOME=str(tmp_path),
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                REGISTER_SETTLE_SEC="0",
                BOOTOUT_POLL_SEC="0.05",
            ),
        )

    def test_아직_남아있으면_bootstrap_을_부르지_않는다(self, tmp_path: Path) -> None:
        결과 = self._돌린다(tmp_path, 남아있는_횟수=3)
        기록 = (tmp_path / "launchctl.log").read_text(encoding="utf-8").split()
        # Order must be bootout, then print confirms it is gone, then bootstrap.
        assert 결과.returncode == 0, 결과.stderr
        첫bootstrap = 기록.index("bootstrap")
        확인횟수 = 기록[:첫bootstrap].count("print")
        assert 확인횟수 >= 3, 기록

    def test_바로_사라지면_기다리지_않는다(self, tmp_path: Path) -> None:
        결과 = self._돌린다(tmp_path, 남아있는_횟수=0)
        기록 = (tmp_path / "launchctl.log").read_text(encoding="utf-8").split()
        assert 결과.returncode == 0, 결과.stderr
        assert 기록[:3] == ["bootout", "print", "bootstrap"], 기록


class Test등록이_실패하면_그렇게_끝난다:
    """Swallowing a bootstrap failure as exit 0 reports an unregistered service as registered."""

    def _돌린다(self, tmp_path: Path) -> subprocess.CompletedProcess[str]:
        (tmp_path / "Library" / "LaunchAgents").mkdir(parents=True)
        (tmp_path / ".testbot").mkdir()
        bin_dir = tmp_path / "가짜bin"
        bin_dir.mkdir()
        가짜 = bin_dir / "launchctl"
        write_fake(
            가짜,
            "#!/bin/bash\n"
            'echo "$1" >> "$HOME/launchctl.log"\n'
            '[ "$1" = print ] && exit 113\n'
            # The same failure launchd produces.
            '[ "$1" = bootstrap ] && { echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; }\n'
            "exit 0\n"
        )
        return subprocess.run(
            ["/bin/bash", str(등록기), "testbot"],
            capture_output=True,
            text=True,
            timeout=60,
            env=dict(
                os.environ,
                HOME=str(tmp_path),
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                REGISTER_SETTLE_SEC="0",
            ),
        )

    def test_종료코드가_0_이_아니다(self, tmp_path: Path) -> None:
        assert self._돌린다(tmp_path).returncode != 0

    def test_어느_역할이_등록되지_않았는지_말한다(self, tmp_path: Path) -> None:
        결과 = self._돌린다(tmp_path)
        assert "등록되지 않았다" in 결과.stderr
        assert "testbot.ingress" in 결과.stderr


class Test감독_등록:
    def _돌린다(
        self, tmp_path: Path, *역할: str, state_dir: Path | None = None
    ) -> tuple[subprocess.CompletedProcess[str], str]:
        (tmp_path / "Library" / "LaunchAgents").mkdir(parents=True, exist_ok=True)
        bin_dir = tmp_path / "가짜bin"
        bin_dir.mkdir(exist_ok=True)
        가짜 = bin_dir / "launchctl"
        write_fake(
            가짜,
            "#!/bin/bash\n"
            'echo "$1 $2" >> "$HOME/launchctl.log"\n'
            '[ "$1" = print ] && exit 113\n'
            "exit 0\n"
        )
        env = dict(
            os.environ,
            HOME=str(tmp_path),
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            REGISTER_SETTLE_SEC="0",
        )
        if state_dir is not None:
            env["STATE_DIR"] = str(state_dir)
        결과 = subprocess.run(
            ["/bin/bash", str(등록기), "testbot", *역할],
            capture_output=True, text=True, timeout=60, env=env,
        )
        기록 = tmp_path / "launchctl.log"
        return 결과, 기록.read_text(encoding="utf-8") if 기록.exists() else ""

    def test_supervisor_만_주면_그것만_등록한다(self, tmp_path: Path) -> None:
        결과, 기록 = self._돌린다(tmp_path, "supervisor")
        assert 결과.returncode == 0, 결과.stderr
        agents = tmp_path / "Library" / "LaunchAgents"
        assert sorted(p.name for p in agents.iterdir()) == ["local.testbot.supervisor.plist"]
        assert "worker" not in 기록 and "ingress" not in 기록
        plist = plistlib.loads((agents / "local.testbot.supervisor.plist").read_bytes())
        assert plist["Label"] == "local.testbot.supervisor"

    @pytest.mark.parametrize("role", ["supervisor", "worker", "ingress"])
    def test_plist_인자가_CLI_파서를_통과한다(self, tmp_path: Path, role: str) -> None:
        """run.sh passes its arguments straight to slack-cli-agent. If the role name and
        command name diverge, argparse exits 2 and launchd restarts every 10 seconds.
        Testing the plist and the parser separately misses this mismatch."""
        from slack_cli_agent.cli import SlackCliAgent

        결과, _ = self._돌린다(tmp_path, role)
        assert 결과.returncode == 0, 결과.stderr
        plist = plistlib.loads(
            (tmp_path / f"Library/LaunchAgents/local.testbot.{role}.plist").read_bytes()
        )
        넘길인자 = plist["ProgramArguments"][2:]
        args = SlackCliAgent().build_parser().parse_args([*넘길인자, "--profile", "testbot"])
        기대 = {"supervisor": "supervise"}.get(role, role)
        assert args.command == 기대

    def test_STATE_DIR_로_상태_디렉터리를_바꾼다(self, tmp_path: Path) -> None:
        sd = tmp_path / ".testbot-sca"
        결과, _ = self._돌린다(tmp_path, "supervisor", state_dir=sd)
        assert 결과.returncode == 0, 결과.stderr
        plist = plistlib.loads(
            (tmp_path / "Library/LaunchAgents/local.testbot.supervisor.plist").read_bytes()
        )
        assert plist["ProgramArguments"][1] == f"{sd}/run.sh"
        assert plist["WorkingDirectory"] == str(sd)
        assert plist["StandardErrorPath"] == f"{sd}/logs/supervisor.err.log"

    def test_모르는_역할은_아무것도_건드리지_않고_실패한다(self, tmp_path: Path) -> None:
        결과, 기록 = self._돌린다(tmp_path, "superviser")
        assert 결과.returncode == 2
        assert 기록 == ""


class Test감독_차단표식:
    """When the supervisor ends with a config error (78), the marker must be at the same
    path as that plist's PathState for restarts to stop. The role name (supervisor) and
    command name (supervise) differ, so if run.sh builds the marker from its first
    argument it lands where PathState does not watch, and launchd restarts every 10 seconds."""

    @pytest.mark.parametrize("role", ["supervisor", "worker", "ingress"])
    def test_78_종료_표식이_PathState_경로와_같다(self, tmp_path: Path, role: str) -> None:
        결과, _ = Test감독_등록()._돌린다(tmp_path, role)
        assert 결과.returncode == 0, 결과.stderr
        plist = plistlib.loads(
            (tmp_path / f"Library/LaunchAgents/local.testbot.{role}.plist").read_bytes()
        )
        run_sh = Path(plist["ProgramArguments"][1])
        봇자리 = run_sh.parent
        (봇자리 / "venv" / "bin").mkdir(parents=True)
        cli = 봇자리 / "venv" / "bin" / "slack-cli-agent"
        write_fake(cli, "#!/bin/bash\nexit 78\n")
        run_sh.write_text(
            (REPO / "tools" / "templates" / "run.sh").read_text(encoding="utf-8")
            .replace("__NAME__", "testbot")
            .replace("__DISPLAY__", "시험봇")
            .replace("__REPO__", str(REPO)),
            encoding="utf-8",
        )
        실행 = subprocess.run(
            plist["ProgramArguments"], capture_output=True, text=True, timeout=30,
            env=dict(os.environ, HOME=str(tmp_path), CAFFEINATE="/nonexistent"),
        )
        assert 실행.returncode == 78, 실행.stderr
        (감시경로,) = plist["KeepAlive"]["PathState"]
        assert Path(감시경로).is_file()
        assert sorted(p.name for p in (봇자리 / "preflight-blocked").iterdir()) == [role]
        # The log the marker points to must be the log the plist actually writes, or the cause is hard to find.
        assert Path(plist["StandardErrorPath"]).name in Path(감시경로).read_text(encoding="utf-8")

    def test_unblock_이_supervisor_표식을_지우고_그_레이블을_띄운다(
        self, tmp_path: Path
    ) -> None:
        봇자리 = tmp_path / ".testbot"
        (봇자리 / "preflight-blocked").mkdir(parents=True)
        (봇자리 / "preflight-blocked" / "supervisor").write_text("x", encoding="utf-8")
        bin_dir = tmp_path / "가짜bin"
        bin_dir.mkdir()
        write_fake(
            (bin_dir / "launchctl"),
            '#!/bin/bash\necho "$@" >> "$HOME/launchctl.log"\n'
        )
        결과 = subprocess.run(
            ["/bin/bash", str(REPO / "tools" / "unblock.sh"), "testbot", "supervisor"],
            capture_output=True, text=True, timeout=30,
            env=dict(os.environ, HOME=str(tmp_path), PATH=f"{bin_dir}:{os.environ['PATH']}"),
        )
        assert 결과.returncode == 0, 결과.stderr
        assert not (봇자리 / "preflight-blocked" / "supervisor").exists()
        assert "local.testbot.supervisor" in (tmp_path / "launchctl.log").read_text(
            encoding="utf-8"
        )
