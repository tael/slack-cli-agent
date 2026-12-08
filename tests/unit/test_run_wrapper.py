"""Wrapper script that launchd runs to start the bot.

When the gate exits 78 (EX_CONFIG) the wrapper must leave a block marker so the
`PathState` condition of `KeepAlive` stops restarts. The shell is tested because
per-bot copies of this logic drift apart.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest
from fake_exec import write_fake

REPO = Path(__file__).resolve().parents[2]
TEMPLATE = REPO / "tools" / "templates" / "run.sh"


def _봇자리(tmp_path: Path, *, 종료코드: int, 지연초: float = 0, term무시: bool = False) -> Path:
    """A fake bot: a CLI stand-in at the venv location with a fixed exit code. The ignore-TERM flag imitates a body that
    survives SIGTERM, as a process slow to exit while cleaning up does.
    """
    d = tmp_path / ".testbot"
    (d / "venv" / "bin").mkdir(parents=True)
    (d / "logs").mkdir()
    cli = d / "venv" / "bin" / "slack-cli-agent"
    무시 = "trap '' TERM INT HUP\n" if term무시 else ""
    write_fake(
        cli,
        "#!/bin/bash\n"
        + 무시
        + f'echo "$@" > "{d}/불린인자.txt"\n'
        + (f"sleep {지연초}\n" if 지연초 else "")
        + f"exit {종료코드}\n"
    )
    return d


def _생길때까지(path: Path, 상한초: float = 10) -> None:
    마감 = time.monotonic() + 상한초
    while not path.exists():
        assert time.monotonic() < 마감, f"{path} 가 {상한초}초 안에 안 생겼다"
        time.sleep(0.02)


def _wrapper(tmp_path: Path, 봇자리: Path) -> Path:
    run = 봇자리 / "run.sh"
    run.write_text(
        TEMPLATE.read_text(encoding="utf-8")
        .replace("__NAME__", "testbot")
        .replace("__DISPLAY__", "시험봇")
        .replace("__REPO__", str(REPO)),
        encoding="utf-8",
    )
    run.chmod(0o755)
    return run


def _실행(
    run: Path, tmp_path: Path, *인자: str, 대기: float = 20
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, HOME=str(tmp_path))
    return subprocess.run(
        ["/bin/bash", str(run), *인자], capture_output=True, text=True, env=env, timeout=대기
    )


def _표식(봇자리: Path, role: str) -> Path:
    return 봇자리 / "preflight-blocked" / role


class Test차단표식:
    @pytest.mark.parametrize("role", ["worker", "ingress"])
    def test_78_이면_역할별_표식을_남긴다(self, tmp_path: Path, role: str) -> None:
        봇 = _봇자리(tmp_path, 종료코드=78)
        결과 = _실행(_wrapper(tmp_path, 봇), tmp_path, role)
        assert 결과.returncode == 78, 결과.stderr
        assert _표식(봇, role).is_file()
        다른역할 = "ingress" if role == "worker" else "worker"
        assert not _표식(봇, 다른역할).exists()

    def test_set_e_가_78_을_삼키지_않는다(self, tmp_path: Path) -> None:
        """Under `set -e`, calling the body directly ends the shell at 78 immediately, leaving no place to write the
        marker; a naive implementation fails here.
        """
        봇 = _봇자리(tmp_path, 종료코드=78)
        결과 = _실행(_wrapper(tmp_path, 봇), tmp_path, "worker")
        assert _표식(봇, "worker").is_file()
        assert 결과.returncode == 78

    @pytest.mark.parametrize("코드", [0, 1, 2])
    def test_78_이_아니면_표식을_안_남긴다(self, tmp_path: Path, 코드: int) -> None:
        """Writing a marker for an ordinary runtime failure would keep the bot down forever after one crash."""
        봇 = _봇자리(tmp_path, 종료코드=코드)
        결과 = _실행(_wrapper(tmp_path, 봇), tmp_path, "worker")
        assert 결과.returncode == 코드
        assert not (봇 / "preflight-blocked").exists() or not _표식(봇, "worker").exists()

    def test_사람이_돌린_preflight_의_78_은_표식이_아니다(self, tmp_path: Path) -> None:
        """`run.sh preflight` is run by a person to see state; making a marker from its 78 would stop the bot from
        starting because of the check.
        """
        봇 = _봇자리(tmp_path, 종료코드=78)
        결과 = _실행(_wrapper(tmp_path, 봇), tmp_path, "preflight")
        assert 결과.returncode == 78
        assert not _표식(봇, "preflight").exists()

    def test_표식에_원인을_찾을_단서가_있다(self, tmp_path: Path) -> None:
        봇 = _봇자리(tmp_path, 종료코드=78)
        _실행(_wrapper(tmp_path, 봇), tmp_path, "worker")
        본문 = _표식(봇, "worker").read_text(encoding="utf-8")
        assert "78" in 본문
        assert "worker" in 본문
        assert "worker.err.log" in 본문


class Test신호전달:
    def test_SIGTERM_을_자식에게_넘긴다(self, tmp_path: Path) -> None:
        """Without exec, launchd's SIGTERM reaches only this shell; if it is not forwarded, the body survives
        holding the socket.
        """
        봇 = _봇자리(tmp_path, 종료코드=0, 지연초=30)
        proc = subprocess.Popen(
            ["/bin/bash", str(_wrapper(tmp_path, 봇)), "worker"],
            env=dict(os.environ, HOME=str(tmp_path)),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # The wrapper installs its TERM trap a few lines after starting the child.
        _생길때까지(봇 / "불린인자.txt")
        time.sleep(0.2)
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)

        # If the stand-in slept the full 30 seconds, the signal never arrived.
        남은 = subprocess.run(
            ["pgrep", "-f", str(봇 / "venv" / "bin" / "slack-cli-agent")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert 남은.returncode != 0, f"본체가 살아 있다 : {남은.stdout}"

        # If the body ended within the grace period, the KILL-wait shell must end with it.
        대기셸 = subprocess.run(
            ["pgrep", "-f", str(봇 / "run.sh")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert 대기셸.returncode != 0, f"KILL 대기 셸이 남았다 : {대기셸.stdout}"

    def test_TERM_을_무시하는_본체도_유예_뒤에_끝난다(self, tmp_path: Path) -> None:
        """If the child ignores TERM, the wrapper never returns from wait, so launchd cannot
        tell whether the service is dead or alive."""
        봇 = _봇자리(tmp_path, 종료코드=0, 지연초=60, term무시=True)
        proc = subprocess.Popen(
            ["/bin/bash", str(_wrapper(tmp_path, 봇)), "worker"],
            env=dict(os.environ, HOME=str(tmp_path), SHUTDOWN_GRACE_SEC="0.5"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # The wrapper installs its TERM trap a few lines after starting the child.
        _생길때까지(봇 / "불린인자.txt")
        time.sleep(0.2)
        proc.send_signal(signal.SIGTERM)
        # Grace 0.5s plus margin; if it does not end, this fails with TimeoutExpired.
        proc.wait(timeout=15)

        남은 = subprocess.run(
            ["pgrep", "-f", str(봇 / "venv" / "bin" / "slack-cli-agent")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert 남은.returncode != 0, f"본체가 살아 있다 : {남은.stdout}"


class Test인자전달:
    def test_역할과_프로필_인자를_본체에_넘긴다(self, tmp_path: Path) -> None:
        봇 = _봇자리(tmp_path, 종료코드=0)
        _실행(_wrapper(tmp_path, 봇), tmp_path, "worker")
        인자 = (봇 / "불린인자.txt").read_text(encoding="utf-8")
        assert "worker" in 인자
        assert "--profile testbot" in 인자
        assert "--profile-dir" in 인자


class Test생성스크립트연결:
    def test_new_bot_이_템플릿을_쓴다(self) -> None:
        """Even if the template is right, a separate run.sh written by new-bot.sh would still give new bots the exec
        version.
        """
        본문 = (REPO / "tools" / "new-bot.sh").read_text(encoding="utf-8")
        assert "templates/run.sh" in 본문
        assert "exec " not in 본문, "생성부가 다시 wrapper 를 직접 쓰고 있다"

    def test_이미_있는_봇을_갱신할_수단이_있다(self) -> None:
        """Fixing only new-bot.sh protects only new bots; running bots hold the old version and lack the block marker.
        """
        동기화 = REPO / "tools" / "sync-run-sh.sh"
        assert 동기화.is_file()
        assert "templates/run.sh" in 동기화.read_text(encoding="utf-8")

    def test_복구_도구가_표식을_먼저_지운다(self) -> None:
        """kickstart starts regardless of KeepAlive conditions; without clearing the marker first it exits 78 again and
        only creates a new marker.
        """
        본문 = (REPO / "tools" / "unblock.sh").read_text(encoding="utf-8")
        assert 본문.index("rm -f") < 본문.index("launchctl kickstart")


class Test기존봇동기화:
    """Re-lay the wrapper of a running bot from the template.

    Bots differ in credential handling: some read `.slack_*_token` files and pass them as env vars, one body reads
    credentials.json itself. If overwriting breaks that, the bot starts without a token.
    """

    동기화 = REPO / "tools" / "sync-run-sh.sh"

    def _봇(self, tmp_path: Path, name: str, *, 토큰파일: bool) -> Path:
        d = tmp_path / f".{name}"
        (d / "venv" / "bin").mkdir(parents=True)
        (d / "logs").mkdir()
        (d / "run.sh").write_text("#!/bin/bash\n# 옛 판\nexec true\n", encoding="utf-8")
        if 토큰파일:
            (d / ".slack_bot_token").write_text("xoxb-시험용\n", encoding="utf-8")
            (d / ".slack_app_token").write_text("xapp-1-시험용\n", encoding="utf-8")
        cli = d / "venv" / "bin" / "slack-cli-agent"
        write_fake(
            cli,
            "#!/bin/bash\n"
            f'echo "BOT=${{SLACK_BOT_TOKEN:-없음}}" > "{d}/받은환경.txt"\n'
            f'echo "APP=${{SLACK_APP_TOKEN:-없음}}" >> "{d}/받은환경.txt"\n'
            "exit 0\n"
        )
        return d

    def _돌린다(self, tmp_path: Path, name: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", str(self.동기화), name],
            capture_output=True,
            text=True,
            timeout=60,
            env=dict(os.environ, HOME=str(tmp_path)),
            check=False,
        )

    def test_토큰_파일을_쓰는_봇의_방식이_유지된다(self, tmp_path: Path) -> None:
        봇 = self._봇(tmp_path, "asuka", 토큰파일=True)
        assert self._돌린다(tmp_path, "asuka").returncode == 0
        _실행(봇 / "run.sh", tmp_path, "worker")
        받은 = (봇 / "받은환경.txt").read_text(encoding="utf-8")
        assert "BOT=xoxb-시험용" in 받은
        assert "APP=xapp-1-시험용" in 받은

    def test_자격_파일을_쓰는_봇에_빈_토큰을_안_넘긴다(self, tmp_path: Path) -> None:
        """Passing an empty string to a bot without a token file makes the body read it as the token and skip
        credentials.json.
        """
        봇 = self._봇(tmp_path, "shinji", 토큰파일=False)
        assert self._돌린다(tmp_path, "shinji").returncode == 0
        _실행(봇 / "run.sh", tmp_path, "worker")
        받은 = (봇 / "받은환경.txt").read_text(encoding="utf-8")
        assert "BOT=없음" in 받은
        assert "APP=없음" in 받은

    def test_credentials_파일이_있어도_환경변수로_안_바꿔_넘긴다(self, tmp_path: Path) -> None:
        봇 = self._봇(tmp_path, "shinji", 토큰파일=False)
        (봇 / "credentials.json").write_text(
            '{"bot_token": "xoxb-자격파일", "app_token": "xapp-1-자격파일"}', encoding="utf-8"
        )
        assert self._돌린다(tmp_path, "shinji").returncode == 0
        _실행(봇 / "run.sh", tmp_path, "worker")
        받은 = (봇 / "받은환경.txt").read_text(encoding="utf-8")
        assert "자격파일" not in 받은
        assert "BOT=없음" in 받은

    def test_덮기_전_판을_남긴다(self, tmp_path: Path) -> None:
        봇 = self._봇(tmp_path, "asuka", 토큰파일=True)
        self._돌린다(tmp_path, "asuka")
        assert "옛 판" in (봇 / "run.sh.bak").read_text(encoding="utf-8")

    def test_깐_것이_차단_표식_동작을_갖는다(self, tmp_path: Path) -> None:
        봇 = self._봇(tmp_path, "asuka", 토큰파일=True)
        self._돌린다(tmp_path, "asuka")
        cli = 봇 / "venv" / "bin" / "slack-cli-agent"
        write_fake(cli, "#!/bin/bash\nexit 78\n")

        결과 = _실행(봇 / "run.sh", tmp_path, "worker")
        assert 결과.returncode == 78
        assert (봇 / "preflight-blocked" / "worker").is_file()

    def test_없는_봇이면_실패한다(self, tmp_path: Path) -> None:
        결과 = self._돌린다(tmp_path, "없는봇")
        assert 결과.returncode != 0


class Test표식을_못_쓰는_경우:
    """If creating the marker itself fails, the 78 block is neutralized. Accepted as an operating limit, but not
    silently: restarts continuing without a marker must be distinguishable in the log from a normal block.
    """

    @pytest.fixture(autouse=True)
    def _권한이_실제로_막는지(self) -> None:
        # root ignores write permission bits; the test would observe nothing there, so it must not stay as a pass.
        if os.geteuid() == 0:
            pytest.skip("root 에서는 권한 비트가 쓰기를 막지 않는다")

    def _못쓰게_만든다(self, 봇자리: Path) -> None:
        (봇자리 / "preflight-blocked").mkdir()
        (봇자리 / "preflight-blocked").chmod(0o500)

    def test_사유를_stderr_에_남긴다(self, tmp_path: Path) -> None:
        봇 = _봇자리(tmp_path, 종료코드=78)
        run = _wrapper(tmp_path, 봇)
        self._못쓰게_만든다(봇)
        try:
            결과 = _실행(run, tmp_path, "worker")
        finally:
            (봇 / "preflight-blocked").chmod(0o700)
        assert "차단 표식을 쓰지 못했다" in 결과.stderr
        assert "재기동이 계속된다" in 결과.stderr

    def test_그래도_78_로_끝난다(self, tmp_path: Path) -> None:
        """Failing to write the marker does not change the exit code; ending with 0 would read as a normal exit to
        launchd.
        """
        봇 = _봇자리(tmp_path, 종료코드=78)
        run = _wrapper(tmp_path, 봇)
        self._못쓰게_만든다(봇)
        try:
            결과 = _실행(run, tmp_path, "worker")
        finally:
            (봇 / "preflight-blocked").chmod(0o700)
        assert 결과.returncode == 78

    def test_반쯤_쓰다_만_표식을_남기지_않는다(self, tmp_path: Path) -> None:
        봇 = _봇자리(tmp_path, 종료코드=78)
        run = _wrapper(tmp_path, 봇)
        self._못쓰게_만든다(봇)
        try:
            _실행(run, tmp_path, "worker")
        finally:
            (봇 / "preflight-blocked").chmod(0o700)
        assert list((봇 / "preflight-blocked").iterdir()) == []


class Test동기화_멱등성:
    """A second sync overwriting run.sh.bak would lose the hand-edited original. The backup exists for comparison, so
    the comparison target would become itself.
    """

    def test_두_번_돌려도_원본_백업이_남는다(self, tmp_path: Path) -> None:
        봇 = Test기존봇동기화()._봇(tmp_path, "asuka", 토큰파일=True)
        Test기존봇동기화()._돌린다(tmp_path, "asuka")
        Test기존봇동기화()._돌린다(tmp_path, "asuka")
        assert "옛 판" in (봇 / "run.sh.bak").read_text(encoding="utf-8")

    def test_같으면_건드리지_않는다(self, tmp_path: Path) -> None:
        Test기존봇동기화()._봇(tmp_path, "asuka", 토큰파일=True)
        Test기존봇동기화()._돌린다(tmp_path, "asuka")
        결과 = Test기존봇동기화()._돌린다(tmp_path, "asuka")
        assert "이미 같다" in 결과.stdout


class Test표식_자리를_못_만드는_경우:
    """The `mkdir -p` failure branch, blocked by a regular file of the same name rather than by permissions, so it
    behaves the same under root or ACL bypass.
    """

    def _막는다(self, 봇자리: Path) -> None:
        (봇자리 / "preflight-blocked").write_text("자리를 차지한 일반 파일\n", encoding="utf-8")

    def test_사유를_stderr_에_남긴다(self, tmp_path: Path) -> None:
        봇 = _봇자리(tmp_path, 종료코드=78)
        run = _wrapper(tmp_path, 봇)
        self._막는다(봇)
        결과 = _실행(run, tmp_path, "worker")
        assert "차단 표식을 만들 자리를 확보하지 못했다" in 결과.stderr
        assert 결과.returncode == 78

    def test_막은_파일을_건드리지_않는다(self, tmp_path: Path) -> None:
        봇 = _봇자리(tmp_path, 종료코드=78)
        run = _wrapper(tmp_path, 봇)
        self._막는다(봇)
        _실행(run, tmp_path, "worker")
        assert (봇 / "preflight-blocked").is_file()


class Test표식을_옮기다_실패하는_경우:
    """The temp file was written but mv fails; unless removed, `.worker.<pid>` piles up on every restart."""

    def test_임시_파일을_남기지_않는다(self, tmp_path: Path) -> None:
        봇 = _봇자리(tmp_path, 종료코드=78)
        run = _wrapper(tmp_path, 봇)
        # Put an always-failing mv at the front of PATH in the wrapper. Directory permissions cannot create this
        # branch: if writing works, a rename in the same place works too.
        가짜 = tmp_path / ".local" / "bin"
        가짜.mkdir(parents=True)
        write_fake((가짜 / "mv"), "#!/bin/bash\nexit 1\n")

        결과 = _실행(run, tmp_path, "worker")

        assert 결과.returncode == 78
        assert "차단 표식을 쓰지 못했다" in 결과.stderr
        # Neither marker nor temp file exists; restarts continue, and that shows only in the stderr above.
        assert list((봇 / "preflight-blocked").iterdir()) == []


class Test표식이_가리키는_로그:
    """The gate writes check results to stdout. launchd splits stdout and stderr into different files, so a marker
    pointing only at the err log leaves the person recovering with an empty file.
    """

    def test_점검_결과가_있는_쪽을_가리킨다(self, tmp_path: Path) -> None:
        봇 = _봇자리(tmp_path, 종료코드=78)
        _실행(_wrapper(tmp_path, 봇), tmp_path, "worker")
        표식내용 = _표식(봇, "worker").read_text(encoding="utf-8")
        assert "worker.out.log" in 표식내용


class Test잠자기방지:
    """Hold off idle system sleep while the bot runs.

    caffeinate must not sit in front of the body (TERM would not reach it), so the body runs
    as a child and caffeinate -w follows its pid.
    """

    def _가짜_caffeinate(self, tmp_path: Path) -> Path:
        가짜 = tmp_path / "caffeinate"
        write_fake(가짜, f'#!/bin/bash\necho "$@" > "{tmp_path}/caffeinate인자.txt"\n')
        return 가짜

    def test_본체_pid_에_caffeinate_s_를_건다(self, tmp_path: Path) -> None:
        봇 = _봇자리(tmp_path, 종료코드=0, 지연초=1)
        cli = 봇 / "venv" / "bin" / "slack-cli-agent"
        write_fake(cli, f'echo $$ > "{봇}/pid.txt"\nexit 0\n')
        run = _wrapper(tmp_path, 봇)
        env = dict(os.environ, HOME=str(tmp_path), CAFFEINATE=str(self._가짜_caffeinate(tmp_path)))
        결과 = subprocess.run(
            ["/bin/bash", str(run), "worker"], capture_output=True, text=True, env=env, timeout=20
        )
        assert 결과.returncode == 0, 결과.stderr
        # caffeinate runs in the background and the wrapper does not wait for it.
        _생길때까지(tmp_path / "caffeinate인자.txt")
        인자 = (tmp_path / "caffeinate인자.txt").read_text(encoding="utf-8").split()
        pid = (봇 / "pid.txt").read_text(encoding="utf-8").strip()
        assert "-s" in 인자
        assert 인자[인자.index("-w") + 1] == pid

    def test_caffeinate_가_없어도_뜨고_종료코드를_지킨다(self, tmp_path: Path) -> None:
        봇 = _봇자리(tmp_path, 종료코드=78)
        run = _wrapper(tmp_path, 봇)
        env = dict(os.environ, HOME=str(tmp_path), CAFFEINATE=str(tmp_path / "없음"))
        결과 = subprocess.run(
            ["/bin/bash", str(run), "worker"], capture_output=True, text=True, env=env, timeout=20
        )
        assert 결과.returncode == 78
        assert _표식(봇, "worker").is_file()


class Test본체_stdin:
    def test_본체_stdin_은_비어_있다(self, tmp_path: Path) -> None:
        """Engine CLIs read stdin before the prompt arg; an inherited open stdin never gets EOF."""
        봇 = _봇자리(tmp_path, 종료코드=0)
        cli = 봇 / "venv" / "bin" / "slack-cli-agent"
        write_fake(cli, f'cat > "{봇}/stdin.txt"\nexit 0\n')
        proc = subprocess.Popen(
            ["/bin/bash", str(_wrapper(tmp_path, 봇)), "worker"],
            env=dict(os.environ, HOME=str(tmp_path)),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            proc.wait(timeout=10)
        finally:
            proc.kill()
            if proc.stdin:
                proc.stdin.close()
        assert proc.returncode == 0
        assert (봇 / "stdin.txt").read_text(encoding="utf-8") == ""


class Test종료유예:
    """The wrapper KILL grace must outlast the worker in-flight wait, and launchd ExitTimeOut
    must match as well.
    """

    def _wrapper_기본값(self) -> float:
        import re

        본문 = TEMPLATE.read_text(encoding="utf-8")
        찾음 = re.search(r'SHUTDOWN_GRACE_SEC="\$\{SHUTDOWN_GRACE_SEC:-(\d+)\}"', 본문)
        assert 찾음, "wrapper 에 유예 기본값이 없다"
        return float(찾음.group(1))

    def test_wrapper_유예가_worker_대기보다_길다(self) -> None:
        from slack_cli_agent.config.settings import RuntimeSettings

        assert self._wrapper_기본값() > RuntimeSettings().shutdown_grace_sec

    def test_프로필이_worker_대기를_wrapper_유예_이상으로_올리지_않는다(self) -> None:
        import json

        기본값 = self._wrapper_기본값()
        for p in (REPO / "profiles").glob("*.json"):
            설정 = json.loads(p.read_text(encoding="utf-8")).get("settings") or {}
            if "shutdown_grace_sec" in 설정:
                assert float(설정["shutdown_grace_sec"]) < 기본값, p.name

    def test_launchd_ExitTimeOut_이_wrapper_유예보다_길다(self) -> None:
        import re

        본문 = (REPO / "tools" / "register-launchd.sh").read_text(encoding="utf-8")
        찾음 = re.search(r"<key>ExitTimeOut</key><integer>(\d+)</integer>", 본문)
        assert 찾음, "plist 에 ExitTimeOut 이 없어 launchd 가 20초 뒤 KILL 한다"
        assert float(찾음.group(1)) > self._wrapper_기본값()
