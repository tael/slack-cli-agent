"""Post-restart mention-reply probe script.

launchctl and the probe tool are swapped via env vars; otherwise these tests would restart real bots and post to the
test channel.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fake_exec import write_fake

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "tools" / "restart-and-probe.sh"


def _stub(tmp_path: Path, name: str, exit_code: str = "0") -> Path:
    path = tmp_path / name
    record = tmp_path / f"{name}.기록"
    write_fake(
        path,
        "#!/bin/bash\n"
        f'echo "$@" >> "{record}"\n'
        f"exit {exit_code}\n"
    )
    return path


def _per_bot_stub(tmp_path: Path, codes: dict[str, str]) -> Path:
    path = tmp_path / "probe-mixed"
    record = tmp_path / "probe-mixed.기록"
    branch = "\n".join(f'  {name}) exit {code} ;;' for name, code in codes.items())
    write_fake(
        path,
        "#!/bin/bash\n"
        f'echo "$@" >> "{record}"\n'
        'case "$1" in\n'
        f"{branch}\n"
        "  *) exit 0 ;;\n"
        "esac\n"
    )
    return path


def _run_interleaved(tmp_path: Path, codes: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "LAUNCHCTL": str(_stub(tmp_path, "launchctl")),
        "PROBE": str(_per_bot_stub(tmp_path, codes)),
        "RESTART_PROBE_WARMUP_SEC": "0",
    }
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), *codes],
        capture_output=True, text=True, env=env, timeout=30,
    )


def _runs(tmp_path: Path, bots: list[str], check_code: str = "0") -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "LAUNCHCTL": str(_stub(tmp_path, "launchctl")),
        "PROBE": str(_stub(tmp_path, "probe", check_code)),
        "RESTART_PROBE_WARMUP_SEC": "0",
    }
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), *bots],
        capture_output=True, text=True, env=env, timeout=30,
    )


def _record(tmp_path: Path, name: str) -> list[str]:
    path = tmp_path / f"{name}.기록"
    return path.read_text(encoding="utf-8").strip().splitlines() if path.exists() else []


class TestRestart:
    def test_brings_up_both_intake_and_worker_per_bot(self, tmp_path: Path) -> None:
        _runs(tmp_path, ["아무봇"])
        invoked = _record(tmp_path, "launchctl")
        assert any("아무봇.ingress" in line for line in invoked)
        assert any("아무봇.worker" in line for line in invoked)

    def test_only_the_bot_that_received_it_runs(self, tmp_path: Path) -> None:
        _runs(tmp_path, ["가봇"])
        assert not any("나봇" in line for line in _record(tmp_path, "launchctl"))


class TestChecking:
    def test_measures_once_per_restarted_bot(self, tmp_path: Path) -> None:
        _runs(tmp_path, ["가봇", "나봇"])
        invoked = _record(tmp_path, "probe")
        assert len(invoked) == 2
        assert invoked[0].startswith("가봇 ") and invoked[1].startswith("나봇 ")

    def test_a_failed_review_gives_a_nonzero_exit_code(self, tmp_path: Path) -> None:
        result = _runs(tmp_path, ["가봇"], check_code="3")
        assert result.returncode != 0

    def test_keeps_measuring_the_rest_even_if_one_bot_fails(self, tmp_path: Path) -> None:
        result = _runs(tmp_path, ["가봇", "나봇"], check_code="1")
        assert len(_record(tmp_path, "probe")) == 2
        assert result.returncode != 0

    def test_prints_result_per_bot(self, tmp_path: Path) -> None:
        result = _runs(tmp_path, ["가봇"], check_code="4")
        assert "가봇" in result.stdout
        assert "4" in result.stdout


class TestThingsThatDidNotReachSlack:
    """The probe tool exits with code 5 when Slack is unreachable; that is reported separately from a bot failure."""

    def test_not_counted_as_bot_failure(self, tmp_path: Path) -> None:
        result = _runs(tmp_path, ["가봇"], check_code="5")
        assert "슬랙에 못 닿음" in result.stdout

    def test_still_exit_code_is_nonzero(self, tmp_path: Path) -> None:
        result = _runs(tmp_path, ["가봇"], check_code="5")
        assert result.returncode != 0

    def test_separates_bot_failure_from_exit_code(self, tmp_path: Path) -> None:
        unreachable = _runs(tmp_path, ["가봇"], check_code="5")
        bot_failure = _runs(tmp_path, ["가봇"], check_code="1")
        assert unreachable.returncode != bot_failure.returncode


class TestWhenResultsAreMixed:

    def test_bot_failure_beats_unreachable(self, tmp_path: Path) -> None:
        result = _run_interleaved(tmp_path, {"가봇": "1", "나봇": "5"})
        assert result.returncode == 1

    def test_no_reaction_comes_out_as_is(self, tmp_path: Path) -> None:
        result = _run_interleaved(tmp_path, {"가봇": "3", "나봇": "5"})
        assert result.returncode == 3

    def test_an_unfinished_one_comes_out_as_is(self, tmp_path: Path) -> None:
        result = _run_interleaved(tmp_path, {"가봇": "4", "나봇": "5"})
        assert result.returncode == 4

    def test_with_only_normal_and_unreachable_the_verdict_is_unreachable(self, tmp_path: Path) -> None:
        result = _run_interleaved(tmp_path, {"가봇": "0", "나봇": "5"})
        assert result.returncode == 5

    def test_it_uses_the_code_that_failed_first(self, tmp_path: Path) -> None:
        result = _run_interleaved(tmp_path, {"가봇": "3", "나봇": "1"})
        assert result.returncode == 3


class TestUnreachableCodeComesFromOnePlace:

    def test_the_values_of_two_files_are_the_same(self) -> None:
        import re

        shell_match = re.search(r"^TRANSPORT_EXIT=(\d+)", SCRIPT.read_text(encoding="utf-8"), re.MULTILINE)
        python_exe = re.search(
            r"^TRANSPORT_EXIT = (\d+)",
            (REPO / "tools" / "test-channel-probe.py").read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        assert shell_match and python_exe
        assert shell_match.group(1) == python_exe.group(1)


class TestDefaultBotList:
    """With no names, bots come from the repo profiles and the installed profile directory."""

    @pytest.mark.slow
    def test_installed_profile_with_an_existing_state_dir_is_restarted(self, tmp_path: Path) -> None:
        profiles = tmp_path / "installed"
        profiles.mkdir()
        state = tmp_path / "state"
        state.mkdir()
        (profiles / "zzbot.json").write_text(f'{{"state_dir": "{state}"}}', encoding="utf-8")
        (profiles / "nostate.json").write_text(f'{{"state_dir": "{tmp_path / "absent"}"}}', encoding="utf-8")
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "SLACK_CLI_AGENT_PROFILE_DIR": str(profiles),
            "LAUNCHCTL": str(_stub(tmp_path, "launchctl")),
            "PROBE": str(_stub(tmp_path, "probe")),
            "RESTART_PROBE_WARMUP_SEC": "0",
        }
        subprocess.run(["/bin/bash", str(SCRIPT)], capture_output=True, text=True, env=env, timeout=30, check=False)
        invoked = _record(tmp_path, "launchctl")
        assert any("zzbot.worker" in line for line in invoked)
        assert not any("nostate" in line for line in invoked)
