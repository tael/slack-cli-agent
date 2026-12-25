"""The registrar writes the concurrent run count into the service file and keeps it on reinstall."""

from __future__ import annotations

import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

from pytest_workers import RUNS_ENV, concurrent_runs

REPO = Path(__file__).resolve().parents[2]
SYSTEMS = ["Darwin", "Linux"]


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A copy of the registrar with fake service commands, so a real install stays inside tmp_path."""
    path = tmp_path / "co"
    (path / "tools").mkdir(parents=True)
    shutil.copy(REPO / "tools" / "register-issue-manager.sh", path / "tools")
    (path / ".venv" / "bin").mkdir(parents=True)
    fakes = {
        path / ".venv" / "bin" / "python": "exit 0",
        tmp_path / "bin" / "git": "echo set",
        tmp_path / "bin" / "plutil": "exit 0",
        tmp_path / "bin" / "systemctl": "exit 0",
        # `print` fails as it does once the service is gone.
        tmp_path / "bin" / "launchctl": '[ "$1" != print ]',
    }
    for fake, body in fakes.items():
        fake.parent.mkdir(exist_ok=True)
        fake.write_text(f"#!/bin/sh\n{body}\n")
        fake.chmod(0o755)
    return path


def register(checkout: Path, system: str, runs: str | None = None) -> subprocess.CompletedProcess[str]:
    home = checkout.parent
    (home / "bin" / "uname").write_text(f"#!/bin/sh\necho {system}\n")
    (home / "bin" / "uname").chmod(0o755)
    env = {"HOME": str(home), "PATH": f"{home / 'bin'}:/usr/bin:/bin", "SCA_HOST_ALIAS": "t1"}
    if runs is not None:
        env[RUNS_ENV] = runs
    return subprocess.run(
        ["/bin/bash", str(checkout / "tools" / "register-issue-manager.sh")],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )


def service_env(home: Path, system: str) -> dict[str, str]:
    """The environment the installed service file gives the daemon."""
    if system == "Darwin":
        plist = home / "Library" / "LaunchAgents" / "local.sca-issue-manager.plist"
        env: dict[str, str] = plistlib.loads(plist.read_bytes())["EnvironmentVariables"]
        return env
    unit = home / ".config" / "systemd" / "user" / "sca-issue-manager.service"
    lines = unit.read_text().splitlines()
    return dict(line.removeprefix("Environment=").split("=", 1) for line in lines if line.startswith("Environment="))


@pytest.mark.slow
@pytest.mark.parametrize("system", SYSTEMS)
def test_a_given_count_is_kept_until_another_is_given(checkout: Path, system: str) -> None:
    for given, expected in (("3", 3), (None, 3), ("", 3), ("2", 2), (None, 2)):
        done = register(checkout, system, given)
        assert done.returncode == 0, done.stderr
        assert concurrent_runs(service_env(checkout.parent, system)) == expected


@pytest.mark.slow
@pytest.mark.parametrize("system", SYSTEMS)
def test_a_host_never_given_a_count_runs_one(checkout: Path, system: str) -> None:
    for _ in range(2):
        done = register(checkout, system)
        assert done.returncode == 0, done.stderr
        assert concurrent_runs(service_env(checkout.parent, system)) == 1


@pytest.mark.slow
def test_a_reformatted_launch_agent_keeps_its_count(checkout: Path) -> None:
    assert register(checkout, "Darwin", "3").returncode == 0
    plist = checkout.parent / "Library" / "LaunchAgents" / "local.sca-issue-manager.plist"
    # plutil and PlistBuddy put key and value on separate lines when they rewrite the file.
    plist.write_bytes(plistlib.dumps(plistlib.loads(plist.read_bytes())))

    assert register(checkout, "Darwin").returncode == 0
    assert concurrent_runs(service_env(checkout.parent, "Darwin")) == 3


@pytest.mark.parametrize("runs", ["0", "two"])
def test_a_count_that_is_no_positive_number_is_refused(checkout: Path, runs: str) -> None:
    done = register(checkout, "Linux", runs)

    assert done.returncode == 2 and RUNS_ENV in done.stderr
    assert not (checkout.parent / ".config").exists()
