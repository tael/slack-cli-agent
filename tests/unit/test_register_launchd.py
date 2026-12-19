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
registrar = REPO / "tools" / "register-launchd.sh"


@pytest.fixture
def generated_plist(tmp_path: Path) -> dict[str, Any]:
    (tmp_path / "Library" / "LaunchAgents").mkdir(parents=True)
    (tmp_path / ".testbot").mkdir()

    # A real launchctl call would touch this machine's services; mask it with a fake.
    bin_dir = tmp_path / "가짜bin"
    bin_dir.mkdir()
    fake = bin_dir / "launchctl"
    # print exits 113 (no service) so a caller waiting for bootout to finish does not
    # stall here.
    write_fake(
        fake,
        "#!/bin/bash\n"
        'echo "launchctl $*" >> "$HOME/launchctl.log"\n'
        '[ "$1" = print ] && exit 113\n'
        "exit 0\n"
    )

    result = subprocess.run(
        ["/bin/bash", str(registrar), "testbot"],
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
    assert result.returncode == 0, result.stderr

    emitted_item = {}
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
        emitted_item[role] = plistlib.loads(path.read_bytes())
    emitted_item["_home"] = str(tmp_path)  # type: ignore[assignment]
    return emitted_item


class TestKeepAliveCondition:
    @pytest.mark.parametrize("role", ["worker", "ingress"])
    def test_keeps_alive_only_when_there_is_no_block_marker(self, generated_plist: dict[str, Any], role: str) -> None:
        home = generated_plist["_home"]
        keep = generated_plist[role]["KeepAlive"]
        # A bare true would restart even with the marker present; the condition itself must exist.
        assert isinstance(keep, dict), f"KeepAlive 가 아직 {keep!r} 이다"
        expected_path = f"{home}/.testbot/preflight-blocked/{role}"
        assert keep["PathState"] == {expected_path: False}

    def test_each_role_looks_at_a_different_marker(self, generated_plist: dict[str, Any]) -> None:
        """If one marker is shared, blocking only ingress also stops the worker."""
        worker = set(generated_plist["worker"]["KeepAlive"]["PathState"])
        ingress = set(generated_plist["ingress"]["KeepAlive"]["PathState"])
        assert worker != ingress

    @pytest.mark.parametrize("role", ["worker", "ingress"])
    def test_marker_path_is_an_absolute_path(self, generated_plist: dict[str, Any], role: str) -> None:
        """launchd resolves relative paths against its own base, so the condition would stay
        false forever and block nothing."""
        for path in generated_plist[role]["KeepAlive"]["PathState"]:
            assert path.startswith("/"), path


class TestExistingSettingsKept:
    @pytest.mark.parametrize("role", ["worker", "ingress"])
    def test_passes_role_as_argument(self, generated_plist: dict[str, Any], role: str) -> None:
        argument = generated_plist[role]["ProgramArguments"]
        assert argument[-1] == role
        assert argument[1].endswith("/.testbot/run.sh")

    @pytest.mark.parametrize("role", ["worker", "ingress"])
    def test_restart_interval_and_log_slot_unchanged(
        self, generated_plist: dict[str, Any], role: str
    ) -> None:
        """This change alters only the KeepAlive condition. If anything else changed too, you
        could not tell what produced what."""
        plist = generated_plist[role]
        assert plist["ThrottleInterval"] == 10
        assert plist["StandardErrorPath"].endswith(f"/logs/{role}.err.log")
        assert plist["StandardOutPath"].endswith(f"/logs/{role}.out.log")
        assert plist["WorkingDirectory"].endswith("/.testbot")


class TestReregistration:
    """Re-registering with the marker in place leaves the bot down even with the fixed
    settings. When it is removed matters: clearing both up front revives the other role
    unintentionally if re-registration fails midway.
    """

    @staticmethod
    def _runs(tmp_path: Path) -> tuple[subprocess.CompletedProcess[str], Path]:
        """Run with a fake launchctl that records call order.

        Seeing only that the marker is gone cannot tell whether it was removed before
        bootstrap or the order was reversed, so the removal trace goes in the same record.
        """
        (tmp_path / "Library" / "LaunchAgents").mkdir(parents=True)
        marker_slot = tmp_path / ".testbot" / "preflight-blocked"
        marker_slot.mkdir(parents=True)
        for role in ("worker", "ingress"):
            (marker_slot / role).write_text("옛 차단", encoding="utf-8")

        bin_dir = tmp_path / "가짜bin"
        bin_dir.mkdir()
        record = tmp_path / "호출.log"
        fake = bin_dir / "launchctl"
        write_fake(
            fake,
            "#!/bin/bash\n"
            # At bootstrap time the role's marker must already be gone; record that fact as it
            # stands at call time.
            f'if [ "$1" = "bootstrap" ]; then\n'
            f'  role=$(basename "$3" .plist)\n'
            f"  role=${{role##*.}}\n"
            # Shell variable names must be ASCII; bash reads a Hangul name as a command.
            f'  if [ -f "{marker_slot}/$role" ]; then state=표식있음; else state=표식없음; fi\n'
            f'  echo "bootstrap $role $state" >> "{record}"\n'
            f"else\n"
            f'  echo "$1 $2" >> "{record}"\n'
            f"fi\n"
            # print exits 113 (no service) so a caller waiting for bootout to finish does not
            # stall here.
            '[ "$1" = print ] && exit 113\n'
            "exit 0\n"
        )

        result = subprocess.run(
            ["/bin/bash", str(registrar), "testbot"],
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
        return result, record

    def test_the_registrar_ends_in_success(self, tmp_path: Path) -> None:
        """Do not declare a pass from the side effects of a failed run."""
        result, _ = self._runs(tmp_path)
        assert result.returncode == 0, result.stderr

    def test_at_bootstrap_that_role_marker_already_absent(self, tmp_path: Path) -> None:
        _, record = self._runs(tmp_path)
        lines = [
            line_text for line_text in record.read_text(encoding="utf-8").splitlines()
            if line_text.startswith("bootstrap")
        ]
        assert lines == [
            "bootstrap ingress 표식없음", "bootstrap worker 표식없음", "bootstrap supervisor 표식없음",
        ]

    def test_every_role_goes_all_the_way_to_bootstrap(self, tmp_path: Path) -> None:
        """Without a supervisor nothing restarts the bot after a merge, and autosync skips it."""
        _, record = self._runs(tmp_path)
        body = record.read_text(encoding="utf-8")
        assert "bootstrap worker" in body
        assert "bootstrap ingress" in body
        assert "bootstrap supervisor" in body


class TestWaitsUntilExistingServiceDisappears:
    """`bootout` is asynchronous.

    `bootstrap` with the same label while the process lingers fails with
    `5: Input/output error`, and the role is left missing from the domain.
    """

    def _runs(self, tmp_path: Path, *, remaining_times: int) -> subprocess.CompletedProcess[str]:
        (tmp_path / "Library" / "LaunchAgents").mkdir(parents=True)
        (tmp_path / ".testbot").mkdir()
        bin_dir = tmp_path / "가짜bin"
        bin_dir.mkdir()
        fake = bin_dir / "launchctl"
        # After bootout, print returns "still present" a few times; a bootstrap call in that
        # window is recorded and the test detects it.
        write_fake(
            fake,
            f"""#!/bin/bash
LOG="$HOME/launchctl.log"
CNT="$HOME/print.count"
echo "$1" >> "$LOG"
case "$1" in
  print)
    n=$(cat "$CNT" 2>/dev/null || echo 0)
    echo $((n + 1)) > "$CNT"
    [ "$n" -lt {remaining_times} ] && exit 0
    exit 113
    ;;
  bootout) echo 0 > "$CNT" ;;
esac
exit 0
"""
        )
        return subprocess.run(
            ["/bin/bash", str(registrar), "testbot"],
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

    @pytest.mark.slow
    def test_still_remaining_does_not_call_bootstrap(self, tmp_path: Path) -> None:
        result = self._runs(tmp_path, remaining_times=3)
        record = (tmp_path / "launchctl.log").read_text(encoding="utf-8").split()
        # Order must be bootout, then print confirms it is gone, then bootstrap.
        assert result.returncode == 0, result.stderr
        first_bootstrap = record.index("bootstrap")
        confirm_count = record[:first_bootstrap].count("print")
        assert confirm_count >= 3, record

    def test_if_it_vanishes_right_away_it_does_not_wait(self, tmp_path: Path) -> None:
        result = self._runs(tmp_path, remaining_times=0)
        record = (tmp_path / "launchctl.log").read_text(encoding="utf-8").split()
        assert result.returncode == 0, result.stderr
        assert record[:3] == ["bootout", "print", "bootstrap"], record


class TestRegistrationFailureEndsThatWay:
    """Swallowing a bootstrap failure as exit 0 reports an unregistered service as registered."""

    def _runs(self, tmp_path: Path) -> subprocess.CompletedProcess[str]:
        (tmp_path / "Library" / "LaunchAgents").mkdir(parents=True)
        (tmp_path / ".testbot").mkdir()
        bin_dir = tmp_path / "가짜bin"
        bin_dir.mkdir()
        fake = bin_dir / "launchctl"
        write_fake(
            fake,
            "#!/bin/bash\n"
            'echo "$1" >> "$HOME/launchctl.log"\n'
            '[ "$1" = print ] && exit 113\n'
            # The same failure launchd produces.
            '[ "$1" = bootstrap ] && { echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; }\n'
            "exit 0\n"
        )
        return subprocess.run(
            ["/bin/bash", str(registrar), "testbot"],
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

    def test_the_exit_code_is_not_0(self, tmp_path: Path) -> None:
        assert self._runs(tmp_path).returncode != 0

    def test_says_which_role_was_not_registered(self, tmp_path: Path) -> None:
        result = self._runs(tmp_path)
        assert "등록되지 않았다" in result.stderr
        assert "testbot.ingress" in result.stderr


class Test_supervisor_registration:
    def _runs(
        self, tmp_path: Path, *role: str, state_dir: Path | None = None
    ) -> tuple[subprocess.CompletedProcess[str], str]:
        (tmp_path / "Library" / "LaunchAgents").mkdir(parents=True, exist_ok=True)
        bin_dir = tmp_path / "가짜bin"
        bin_dir.mkdir(exist_ok=True)
        fake = bin_dir / "launchctl"
        write_fake(
            fake,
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
        result = subprocess.run(
            ["/bin/bash", str(registrar), "testbot", *role],
            capture_output=True, text=True, timeout=60, env=env,
        )
        record = tmp_path / "launchctl.log"
        return result, record.read_text(encoding="utf-8") if record.exists() else ""

    def test_given_only_supervisor_registers_only_that(self, tmp_path: Path) -> None:
        result, record = self._runs(tmp_path, "supervisor")
        assert result.returncode == 0, result.stderr
        agents = tmp_path / "Library" / "LaunchAgents"
        assert sorted(p.name for p in agents.iterdir()) == ["local.testbot.supervisor.plist"]
        assert "worker" not in record and "ingress" not in record
        plist = plistlib.loads((agents / "local.testbot.supervisor.plist").read_bytes())
        assert plist["Label"] == "local.testbot.supervisor"

    @pytest.mark.parametrize("role", ["supervisor", "worker", "ingress"])
    def test_plist_argument_passes_the_cli_parser(self, tmp_path: Path, role: str) -> None:
        """run.sh passes its arguments straight to slack-cli-agent. If the role name and
        command name diverge, argparse exits 2 and launchd restarts every 10 seconds.
        Testing the plist and the parser separately misses this mismatch."""
        from slack_cli_agent.cli import SlackCliAgent

        result, _ = self._runs(tmp_path, role)
        assert result.returncode == 0, result.stderr
        plist = plistlib.loads(
            (tmp_path / f"Library/LaunchAgents/local.testbot.{role}.plist").read_bytes()
        )
        passed_args = plist["ProgramArguments"][2:]
        args = SlackCliAgent().build_parser().parse_args([*passed_args, "--profile", "testbot"])
        expected = {"supervisor": "supervise"}.get(role, role)
        assert args.command == expected

    def test_state_dir_changes_state_directory(self, tmp_path: Path) -> None:
        sd = tmp_path / ".testbot-sca"
        result, _ = self._runs(tmp_path, "supervisor", state_dir=sd)
        assert result.returncode == 0, result.stderr
        plist = plistlib.loads(
            (tmp_path / "Library/LaunchAgents/local.testbot.supervisor.plist").read_bytes()
        )
        assert plist["ProgramArguments"][1] == f"{sd}/run.sh"
        assert plist["WorkingDirectory"] == str(sd)
        assert plist["StandardErrorPath"] == f"{sd}/logs/supervisor.err.log"

    def test_an_unknown_role_touches_nothing_and_fails(self, tmp_path: Path) -> None:
        result, record = self._runs(tmp_path, "superviser")
        assert result.returncode == 2
        assert record == ""


class TestSupervisorBlockMarker:
    """When the supervisor ends with a config error (78), the marker must be at the same
    path as that plist's PathState for restarts to stop. The role name (supervisor) and
    command name (supervise) differ, so if run.sh builds the marker from its first
    argument it lands where PathState does not watch, and launchd restarts every 10 seconds."""

    @pytest.mark.parametrize("role", ["supervisor", "worker", "ingress"])
    def test_78_exit_marker_matches_pathstate_path(self, tmp_path: Path, role: str) -> None:
        result, _ = Test_supervisor_registration()._runs(tmp_path, role)
        assert result.returncode == 0, result.stderr
        plist = plistlib.loads(
            (tmp_path / f"Library/LaunchAgents/local.testbot.{role}.plist").read_bytes()
        )
        run_sh = Path(plist["ProgramArguments"][1])
        bot_slot = run_sh.parent
        (bot_slot / "venv" / "bin").mkdir(parents=True)
        cli = bot_slot / "venv" / "bin" / "slack-cli-agent"
        write_fake(cli, "#!/bin/bash\nexit 78\n")
        run_sh.write_text(
            (REPO / "tools" / "templates" / "run.sh").read_text(encoding="utf-8")
            .replace("__NAME__", "testbot")
            .replace("__DISPLAY__", "시험봇")
            .replace("__REPO__", str(REPO)),
            encoding="utf-8",
        )
        execution = subprocess.run(
            plist["ProgramArguments"], capture_output=True, text=True, timeout=30,
            env=dict(os.environ, HOME=str(tmp_path), CAFFEINATE="/nonexistent"),
        )
        assert execution.returncode == 78, execution.stderr
        (watch_path,) = plist["KeepAlive"]["PathState"]
        assert Path(watch_path).is_file()
        assert sorted(p.name for p in (bot_slot / "preflight-blocked").iterdir()) == [role]
        # The log the marker points to must be the log the plist actually writes, or the cause is hard to find.
        assert Path(plist["StandardErrorPath"]).name in Path(watch_path).read_text(encoding="utf-8")

    def test_unblock_removes_the_supervisor_marker_and_raises_that_label(
        self, tmp_path: Path
    ) -> None:
        bot_slot = tmp_path / ".testbot"
        (bot_slot / "preflight-blocked").mkdir(parents=True)
        (bot_slot / "preflight-blocked" / "supervisor").write_text("x", encoding="utf-8")
        bin_dir = tmp_path / "가짜bin"
        bin_dir.mkdir()
        write_fake(
            (bin_dir / "launchctl"),
            '#!/bin/bash\necho "$@" >> "$HOME/launchctl.log"\n'
        )
        result = subprocess.run(
            ["/bin/bash", str(REPO / "tools" / "unblock.sh"), "testbot", "supervisor"],
            capture_output=True, text=True, timeout=30,
            env=dict(os.environ, HOME=str(tmp_path), PATH=f"{bin_dir}:{os.environ['PATH']}"),
        )
        assert result.returncode == 0, result.stderr
        assert not (bot_slot / "preflight-blocked" / "supervisor").exists()
        assert "local.testbot.supervisor" in (tmp_path / "launchctl.log").read_text(
            encoding="utf-8"
        )
