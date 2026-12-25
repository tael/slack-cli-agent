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
from collections.abc import Callable
from pathlib import Path

import pytest
from fake_exec import write_fake

REPO = Path(__file__).resolve().parents[2]
TEMPLATE = REPO / "tools" / "templates" / "run.sh"


def _bot_slot(tmp_path: Path, *, exit_code: int, delay_sec: float = 0, term_ignored: bool = False) -> Path:
    """A fake bot: a CLI stand-in at the venv location with a fixed exit code. The ignore-TERM flag imitates a body that
    survives SIGTERM, as a process slow to exit while cleaning up does.
    """
    d = tmp_path / ".testbot"
    (d / "venv" / "bin").mkdir(parents=True)
    (d / "logs").mkdir()
    cli = d / "venv" / "bin" / "slack-cli-agent"
    ignored = "trap '' TERM INT HUP\n" if term_ignored else ""
    write_fake(
        cli,
        "#!/bin/bash\n"
        + ignored
        + f'echo "$@" > "{d}/불린인자.txt"\n'
        + (f"sleep {delay_sec}\n" if delay_sec else "")
        + f"exit {exit_code}\n"
    )
    return d


def _close_pipes(proc: subprocess.Popen[bytes]) -> None:
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            pipe.close()


def _until(done: Callable[[], bool], failure: str, upper_bound_sec: float = 10) -> None:
    closing = time.monotonic() + upper_bound_sec
    while not done():
        assert time.monotonic() < closing, f"{upper_bound_sec}초 안에 {failure}"
        time.sleep(0.02)


def _until_created(path: Path) -> None:
    _until(path.exists, f"{path} 가 안 생겼다")


def _until_lines(path: Path, count: int) -> None:
    def reached() -> bool:
        return path.exists() and path.read_text(encoding="utf-8").count("\n") >= count

    _until(reached, f"{path} 가 {count}줄이 안 됐다")


def _until_trap_installed(bot_slot: Path) -> None:
    """The wrapper installs its TERM trap a few lines after starting the child, with nothing to observe."""
    _until_created(bot_slot / "불린인자.txt")
    time.sleep(0.2)


def _unused_grace() -> str:
    """A grace value no other test process uses, so pgrep finds only this wrapper's timer."""
    return f"300.{os.getpid()}"


def _pids(pattern: str) -> list[str]:
    found = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, check=False, timeout=5)
    return found.stdout.split()


def _timers(grace: str) -> list[str]:
    return _pids(f"^perl -e .* {grace} [0-9]+$")


def _wrapper(tmp_path: Path, bot_slot: Path) -> Path:
    run = bot_slot / "run.sh"
    run.write_text(
        TEMPLATE.read_text(encoding="utf-8")
        .replace("__NAME__", "testbot")
        .replace("__DISPLAY__", "시험봇")
        .replace("__REPO__", str(REPO))
        .replace("__PROFILE_DIR__", str(tmp_path / "profiles")),
        encoding="utf-8",
    )
    run.chmod(0o755)
    return run


def _execution(
    run: Path, tmp_path: Path, *argument: str, standby: float = 20
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, HOME=str(tmp_path))
    return subprocess.run(
        ["/bin/bash", str(run), *argument], capture_output=True, text=True, env=env, timeout=standby
    )


def _marker(bot_slot: Path, role: str) -> Path:
    return bot_slot / "preflight-blocked" / role


class TestBlockMarker:
    @pytest.mark.slow
    @pytest.mark.parametrize("role", ["worker", "ingress"])
    def test_78_leaves_per_role_marker(self, tmp_path: Path, role: str) -> None:
        bot = _bot_slot(tmp_path, exit_code=78)
        result = _execution(_wrapper(tmp_path, bot), tmp_path, role)
        assert result.returncode == 78, result.stderr
        assert _marker(bot, role).is_file()
        other_role = "ingress" if role == "worker" else "worker"
        assert not _marker(bot, other_role).exists()

    def test_set_e_does_not_swallow_78(self, tmp_path: Path) -> None:
        """Under `set -e`, calling the body directly ends the shell at 78 immediately, leaving no place to write the
        marker; a naive implementation fails here.
        """
        bot = _bot_slot(tmp_path, exit_code=78)
        result = _execution(_wrapper(tmp_path, bot), tmp_path, "worker")
        assert _marker(bot, "worker").is_file()
        assert result.returncode == 78

    @pytest.mark.parametrize("code", [0, 1, 2])
    def test_no_marker_unless_78(self, tmp_path: Path, code: int) -> None:
        """Writing a marker for an ordinary runtime failure would keep the bot down forever after one crash."""
        bot = _bot_slot(tmp_path, exit_code=code)
        result = _execution(_wrapper(tmp_path, bot), tmp_path, "worker")
        assert result.returncode == code
        assert not (bot / "preflight-blocked").exists() or not _marker(bot, "worker").exists()

    def test_78_of_preflight_run_by_human_is_not_marker(self, tmp_path: Path) -> None:
        """`run.sh preflight` is run by a person to see state; making a marker from its 78 would stop the bot from
        starting because of the check.
        """
        bot = _bot_slot(tmp_path, exit_code=78)
        result = _execution(_wrapper(tmp_path, bot), tmp_path, "preflight")
        assert result.returncode == 78
        assert not _marker(bot, "preflight").exists()

    def test_marker_has_a_clue_to_find_the_cause(self, tmp_path: Path) -> None:
        bot = _bot_slot(tmp_path, exit_code=78)
        _execution(_wrapper(tmp_path, bot), tmp_path, "worker")
        body = _marker(bot, "worker").read_text(encoding="utf-8")
        assert "78" in body
        assert "worker" in body
        assert "worker.err.log" in body


class TestSignalDelivery:
    def test_passes_sigterm_to_child(self, tmp_path: Path) -> None:
        """Without exec, launchd's SIGTERM reaches only this shell; if it is not forwarded, the body survives
        holding the socket.
        """
        bot = _bot_slot(tmp_path, exit_code=0, delay_sec=30)
        grace = _unused_grace()
        proc = subprocess.Popen(
            ["/bin/bash", str(_wrapper(tmp_path, bot)), "worker"],
            env=dict(os.environ, HOME=str(tmp_path), SHUTDOWN_GRACE_SEC=grace),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _until_trap_installed(bot)
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)

        # If the stand-in slept the full 30 seconds, the signal never arrived.
        remaining = _pids(str(bot / "venv" / "bin" / "slack-cli-agent"))
        assert not remaining, f"본체가 살아 있다 : {remaining}"

        # If the body ended within the grace period, the KILL-wait shell must end with it.
        waiting_shell = _pids(str(bot / "run.sh"))
        assert not waiting_shell, f"KILL 대기 셸이 남았다 : {waiting_shell}"
        assert _timers(grace) == [], "KILL 타이머가 남았다"

    @pytest.mark.slow
    def test_main_body_ignoring_term_also_ends_after_grace(self, tmp_path: Path) -> None:
        """If the child ignores TERM, the wrapper never returns from wait, so launchd cannot
        tell whether the service is dead or alive."""
        bot = _bot_slot(tmp_path, exit_code=0, delay_sec=60, term_ignored=True)
        proc = subprocess.Popen(
            ["/bin/bash", str(_wrapper(tmp_path, bot)), "worker"],
            env=dict(os.environ, HOME=str(tmp_path), SHUTDOWN_GRACE_SEC="0.5"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        _until_trap_installed(bot)
        proc.send_signal(signal.SIGTERM)
        # Grace 0.5s plus margin; if it does not end, this fails with TimeoutExpired.
        proc.wait(timeout=15)
        _close_pipes(proc)

        remaining = _pids(str(bot / "venv" / "bin" / "slack-cli-agent"))
        assert not remaining, f"본체가 살아 있다 : {remaining}"


class TestRepeatedSignals:
    """A second signal during shutdown interrupts `wait` again; the wrapper must still outlive the body."""

    def test_waits_for_body_and_keeps_one_kill_timer(self, tmp_path: Path) -> None:
        bot = _bot_slot(tmp_path, exit_code=0)
        cli = bot / "venv" / "bin" / "slack-cli-agent"
        write_fake(
            cli,
            "#!/bin/bash\n"
            f"trap 'echo TERM >> \"{bot}/signals.txt\"' TERM\n"
            f'touch "{bot}/불린인자.txt"\n'
            f'while [ ! -e "{bot}/release" ]; do sleep 0.02; done\n'
            "exit 7\n",
        )
        grace = _unused_grace()
        proc = subprocess.Popen(
            ["/bin/bash", str(_wrapper(tmp_path, bot)), "worker"],
            env=dict(os.environ, HOME=str(tmp_path), SHUTDOWN_GRACE_SEC=grace),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        try:
            _until_trap_installed(bot)
            for count in (1, 2, 3):
                proc.send_signal(signal.SIGTERM)
                _until_lines(bot / "signals.txt", count)
            with pytest.raises(subprocess.TimeoutExpired):
                proc.wait(timeout=0.3)
            assert len(_timers(grace)) == 1

            (bot / "release").touch()
            assert proc.wait(timeout=10) == 7
            assert _timers(grace) == []
        finally:
            (bot / "release").touch()
            proc.kill()
            proc.wait(timeout=10)
            for pid in _timers(grace):
                os.kill(int(pid), signal.SIGKILL)


class TestArgumentPassing:
    def test_passes_role_and_profile_arguments_to_main_body(self, tmp_path: Path) -> None:
        bot = _bot_slot(tmp_path, exit_code=0)
        _execution(_wrapper(tmp_path, bot), tmp_path, "worker")
        argument = (bot / "불린인자.txt").read_text(encoding="utf-8")
        assert "worker" in argument
        assert "--profile testbot" in argument
        assert "--profile-dir" in argument


class TestGenerationScriptConnection:
    def test_new_bot_uses_the_template(self) -> None:
        """Even if the template is right, a separate run.sh written by new-bot.sh would still give new bots the exec
        version.
        """
        body = (REPO / "tools" / "new-bot.sh").read_text(encoding="utf-8")
        assert "templates/run.sh" in body
        assert "exec " not in body, "생성부가 다시 wrapper 를 직접 쓰고 있다"

    def test_has_means_to_update_existing_bot(self) -> None:
        """Fixing only new-bot.sh protects only new bots; running bots hold the old version and lack the block marker.
        """
        sync = REPO / "tools" / "sync-run-sh.sh"
        assert sync.is_file()
        assert "templates/run.sh" in sync.read_text(encoding="utf-8")

    def test_recovery_tool_deletes_marker_first(self) -> None:
        """kickstart starts regardless of KeepAlive conditions; without clearing the marker first it exits 78 again and
        only creates a new marker.
        """
        body = (REPO / "tools" / "unblock.sh").read_text(encoding="utf-8")
        assert body.index("rm -f") < body.index("launchctl kickstart")


@pytest.mark.slow
class Test_existing_bot_sync:
    """Re-lay the wrapper of a running bot from the template.

    Bots differ in credential handling: some read `.slack_*_token` files and pass them as env vars, one body reads
    credentials.json itself. If overwriting breaks that, the bot starts without a token.
    """

    sync = REPO / "tools" / "sync-run-sh.sh"

    def _bot(self, tmp_path: Path, name: str, *, token_file: bool) -> Path:
        d = tmp_path / f".{name}"
        (d / "venv" / "bin").mkdir(parents=True)
        (d / "logs").mkdir()
        (d / "run.sh").write_text("#!/bin/bash\n# 옛 판\nexec true\n", encoding="utf-8")
        if token_file:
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

    def _runs(self, tmp_path: Path, name: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", str(self.sync), name],
            capture_output=True,
            text=True,
            timeout=60,
            env=dict(os.environ, HOME=str(tmp_path)),
            check=False,
        )

    def test_bot_using_token_file_keeps_its_way(self, tmp_path: Path) -> None:
        bot = self._bot(tmp_path, "asuka", token_file=True)
        assert self._runs(tmp_path, "asuka").returncode == 0
        _execution(bot / "run.sh", tmp_path, "worker")
        received = (bot / "받은환경.txt").read_text(encoding="utf-8")
        assert "BOT=xoxb-시험용" in received
        assert "APP=xapp-1-시험용" in received

    def test_does_not_pass_blank_token_to_bot_using_credential_file(self, tmp_path: Path) -> None:
        """Passing an empty string to a bot without a token file makes the body read it as the token and skip
        credentials.json.
        """
        bot = self._bot(tmp_path, "shinji", token_file=False)
        assert self._runs(tmp_path, "shinji").returncode == 0
        _execution(bot / "run.sh", tmp_path, "worker")
        received = (bot / "받은환경.txt").read_text(encoding="utf-8")
        assert "BOT=없음" in received
        assert "APP=없음" in received

    def test_credentials_file_not_converted_to_env_var_even_if_present(self, tmp_path: Path) -> None:
        bot = self._bot(tmp_path, "shinji", token_file=False)
        (bot / "credentials.json").write_text(
            '{"bot_token": "xoxb-자격파일", "app_token": "xapp-1-자격파일"}', encoding="utf-8"
        )
        assert self._runs(tmp_path, "shinji").returncode == 0
        _execution(bot / "run.sh", tmp_path, "worker")
        received = (bot / "받은환경.txt").read_text(encoding="utf-8")
        assert "자격파일" not in received
        assert "BOT=없음" in received

    def test_leaves_the_pre_overwrite_version(self, tmp_path: Path) -> None:
        bot = self._bot(tmp_path, "asuka", token_file=True)
        self._runs(tmp_path, "asuka")
        assert "옛 판" in (bot / "run.sh.bak").read_text(encoding="utf-8")

    def test_the_installed_copy_has_blocking_marker_behavior(self, tmp_path: Path) -> None:
        bot = self._bot(tmp_path, "asuka", token_file=True)
        self._runs(tmp_path, "asuka")
        cli = bot / "venv" / "bin" / "slack-cli-agent"
        write_fake(cli, "#!/bin/bash\nexit 78\n")

        result = _execution(bot / "run.sh", tmp_path, "worker")
        assert result.returncode == 78
        assert (bot / "preflight-blocked" / "worker").is_file()

    def test_missing_bot_fails(self, tmp_path: Path) -> None:
        result = self._runs(tmp_path, "없는봇")
        assert result.returncode != 0


class TestWhenMarkerCannotBeWritten:
    """If creating the marker itself fails, the 78 block is neutralized. Accepted as an operating limit, but not
    silently: restarts continuing without a marker must be distinguishable in the log from a normal block.
    """

    @pytest.fixture(autouse=True)
    def _whether_permission_actually_blocks(self) -> None:
        # root ignores write permission bits; the test would observe nothing there, so it must not stay as a pass.
        if os.geteuid() == 0:
            pytest.skip("root 에서는 권한 비트가 쓰기를 막지 않는다")

    def _make_unusable(self, bot_slot: Path) -> None:
        (bot_slot / "preflight-blocked").mkdir()
        (bot_slot / "preflight-blocked").chmod(0o500)

    def test_writes_reason_to_stderr(self, tmp_path: Path) -> None:
        bot = _bot_slot(tmp_path, exit_code=78)
        run = _wrapper(tmp_path, bot)
        self._make_unusable(bot)
        try:
            result = _execution(run, tmp_path, "worker")
        finally:
            (bot / "preflight-blocked").chmod(0o700)
        assert "차단 표식을 쓰지 못했다" in result.stderr
        assert "재기동이 계속된다" in result.stderr

    def test_still_ends_with_78(self, tmp_path: Path) -> None:
        """Failing to write the marker does not change the exit code; ending with 0 would read as a normal exit to
        launchd.
        """
        bot = _bot_slot(tmp_path, exit_code=78)
        run = _wrapper(tmp_path, bot)
        self._make_unusable(bot)
        try:
            result = _execution(run, tmp_path, "worker")
        finally:
            (bot / "preflight-blocked").chmod(0o700)
        assert result.returncode == 78

    def test_a_half_written_marker_is_not_left(self, tmp_path: Path) -> None:
        bot = _bot_slot(tmp_path, exit_code=78)
        run = _wrapper(tmp_path, bot)
        self._make_unusable(bot)
        try:
            _execution(run, tmp_path, "worker")
        finally:
            (bot / "preflight-blocked").chmod(0o700)
        assert list((bot / "preflight-blocked").iterdir()) == []


class TestSyncIdempotency:
    """A second sync overwriting run.sh.bak would lose the hand-edited original. The backup exists for comparison, so
    the comparison target would become itself.
    """

    def test_the_source_backup_remains_even_when_run_twice(self, tmp_path: Path) -> None:
        bot = Test_existing_bot_sync()._bot(tmp_path, "asuka", token_file=True)
        Test_existing_bot_sync()._runs(tmp_path, "asuka")
        Test_existing_bot_sync()._runs(tmp_path, "asuka")
        assert "옛 판" in (bot / "run.sh.bak").read_text(encoding="utf-8")

    def test_equal_leaves_it_untouched(self, tmp_path: Path) -> None:
        Test_existing_bot_sync()._bot(tmp_path, "asuka", token_file=True)
        Test_existing_bot_sync()._runs(tmp_path, "asuka")
        result = Test_existing_bot_sync()._runs(tmp_path, "asuka")
        assert "이미 같다" in result.stdout


class TestWhenMarkerLocationCannotBeCreated:
    """The `mkdir -p` failure branch, blocked by a regular file of the same name rather than by permissions, so it
    behaves the same under root or ACL bypass.
    """

    def _blocks(self, bot_slot: Path) -> None:
        (bot_slot / "preflight-blocked").write_text("자리를 차지한 일반 파일\n", encoding="utf-8")

    def test_writes_reason_to_stderr(self, tmp_path: Path) -> None:
        bot = _bot_slot(tmp_path, exit_code=78)
        run = _wrapper(tmp_path, bot)
        self._blocks(bot)
        result = _execution(run, tmp_path, "worker")
        assert "차단 표식을 만들 자리를 확보하지 못했다" in result.stderr
        assert result.returncode == 78

    def test_it_does_not_touch_a_blocked_file(self, tmp_path: Path) -> None:
        bot = _bot_slot(tmp_path, exit_code=78)
        run = _wrapper(tmp_path, bot)
        self._blocks(bot)
        _execution(run, tmp_path, "worker")
        assert (bot / "preflight-blocked").is_file()


class TestWhenMarkerMoveFails:
    """The temp file was written but mv fails; unless removed, `.worker.<pid>` piles up on every restart."""

    def test_leaves_no_temporary_file(self, tmp_path: Path) -> None:
        bot = _bot_slot(tmp_path, exit_code=78)
        run = _wrapper(tmp_path, bot)
        # Put an always-failing mv at the front of PATH in the wrapper. Directory permissions cannot create this
        # branch: if writing works, a rename in the same place works too.
        fake = tmp_path / ".local" / "bin"
        fake.mkdir(parents=True)
        write_fake((fake / "mv"), "#!/bin/bash\nexit 1\n")

        result = _execution(run, tmp_path, "worker")

        assert result.returncode == 78
        assert "차단 표식을 쓰지 못했다" in result.stderr
        # Neither marker nor temp file exists; restarts continue, and that shows only in the stderr above.
        assert list((bot / "preflight-blocked").iterdir()) == []


class TestLogMarkerPointsTo:
    """The gate writes check results to stdout. launchd splits stdout and stderr into different files, so a marker
    pointing only at the err log leaves the person recovering with an empty file.
    """

    def test_it_points_to_the_side_that_has_the_review_result(self, tmp_path: Path) -> None:
        bot = _bot_slot(tmp_path, exit_code=78)
        _execution(_wrapper(tmp_path, bot), tmp_path, "worker")
        marker_content = _marker(bot, "worker").read_text(encoding="utf-8")
        assert "worker.out.log" in marker_content


class TestSleepPrevention:
    """Hold off idle system sleep while the bot runs.

    caffeinate must not sit in front of the body (TERM would not reach it), so the body runs
    as a child and caffeinate -w follows its pid.
    """

    def _fake_caffeinate(self, tmp_path: Path) -> Path:
        fake = tmp_path / "caffeinate"
        # Publish by rename: a plain redirect creates the file empty before the arguments are
        # written, so a reader that waits only for existence can see it empty.
        write_fake(
            fake,
            f'#!/bin/bash\necho "$@" > "{tmp_path}/caffeinate인자.tmp"\n'
            f'mv "{tmp_path}/caffeinate인자.tmp" "{tmp_path}/caffeinate인자.txt"\n',
        )
        return fake

    def test_attaches_caffeinate_s_to_main_pid(self, tmp_path: Path) -> None:
        bot = _bot_slot(tmp_path, exit_code=0, delay_sec=1)
        cli = bot / "venv" / "bin" / "slack-cli-agent"
        write_fake(cli, f'echo $$ > "{bot}/pid.txt"\nexit 0\n')
        run = _wrapper(tmp_path, bot)
        env = dict(os.environ, HOME=str(tmp_path), CAFFEINATE=str(self._fake_caffeinate(tmp_path)))
        result = subprocess.run(
            ["/bin/bash", str(run), "worker"], capture_output=True, text=True, env=env, timeout=20
        )
        assert result.returncode == 0, result.stderr
        # caffeinate runs in the background and the wrapper does not wait for it.
        _until_created(tmp_path / "caffeinate인자.txt")
        argument = (tmp_path / "caffeinate인자.txt").read_text(encoding="utf-8").split()
        pid = (bot / "pid.txt").read_text(encoding="utf-8").strip()
        assert "-s" in argument
        assert argument[argument.index("-w") + 1] == pid

    def test_starts_without_caffeinate_and_keeps_exit_code(self, tmp_path: Path) -> None:
        bot = _bot_slot(tmp_path, exit_code=78)
        run = _wrapper(tmp_path, bot)
        env = dict(os.environ, HOME=str(tmp_path), CAFFEINATE=str(tmp_path / "없음"))
        result = subprocess.run(
            ["/bin/bash", str(run), "worker"], capture_output=True, text=True, env=env, timeout=20
        )
        assert result.returncode == 78
        assert _marker(bot, "worker").is_file()


class TestMainBodyStdin:
    @pytest.mark.slow
    def test_main_stdin_is_empty(self, tmp_path: Path) -> None:
        """Engine CLIs read stdin before the prompt arg; an inherited open stdin never gets EOF."""
        bot = _bot_slot(tmp_path, exit_code=0)
        cli = bot / "venv" / "bin" / "slack-cli-agent"
        write_fake(cli, f'cat > "{bot}/stdin.txt"\nexit 0\n')
        proc = subprocess.Popen(
            ["/bin/bash", str(_wrapper(tmp_path, bot)), "worker"],
            env=dict(os.environ, HOME=str(tmp_path)),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            proc.wait(timeout=10)
        finally:
            proc.kill()
            _close_pipes(proc)
        assert proc.returncode == 0
        assert (bot / "stdin.txt").read_text(encoding="utf-8") == ""


class TestShutdownGrace:
    """The wrapper KILL grace must outlast the worker in-flight wait, and launchd ExitTimeOut
    must match as well.
    """

    def _wrapper_default(self) -> float:
        import re

        body = TEMPLATE.read_text(encoding="utf-8")
        found = re.search(r'SHUTDOWN_GRACE_SEC="\$\{SHUTDOWN_GRACE_SEC:-(\d+)\}"', body)
        assert found, "wrapper 에 유예 기본값이 없다"
        return float(found.group(1))

    def test_wrapper_grace_is_longer_than_the_worker_standby(self) -> None:
        from slack_cli_agent.config.settings import RuntimeSettings

        assert self._wrapper_default() > RuntimeSettings().shutdown_grace_sec

    def test_profile_does_not_raise_worker_standby_above_the_wrapper_grace(self) -> None:
        import json

        default_value = self._wrapper_default()
        for p in (REPO / "profiles").glob("*.json"):
            config = json.loads(p.read_text(encoding="utf-8")).get("settings") or {}
            if "shutdown_grace_sec" in config:
                assert float(config["shutdown_grace_sec"]) < default_value, p.name

    def test_launchd_exit_timeout_is_longer_than_the_wrapper_grace(self) -> None:
        import re

        body = (REPO / "tools" / "register-launchd.sh").read_text(encoding="utf-8")
        found = re.search(r"<key>ExitTimeOut</key><integer>(\d+)</integer>", body)
        assert found, "plist 에 ExitTimeOut 이 없어 launchd 가 20초 뒤 KILL 한다"
        assert float(found.group(1)) > self._wrapper_default()
