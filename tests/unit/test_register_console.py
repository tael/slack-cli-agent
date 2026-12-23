"""Registration script for the web console launchd job.

A silent failure looks like a successful replacement, so each known failure is
checked: the port is already taken (bind failure loops restarts), no bot
profile exists in the profile directory, and startup is not verified over HTTP.

launchctl, lsof and curl are swapped via env vars; HOME is a temp dir so the
real LaunchAgents are untouched.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fake_exec import write_fake

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "tools" / "register-console.sh"

pytestmark = pytest.mark.slow


def _stub(path: Path, body: str) -> Path:
    write_fake(path, "#!/bin/bash\n" + body)
    return path


def _prepare(tmp_path: Path, *, port_occupancy: str = "", healthy: bool = True) -> dict[str, str]:
    home = tmp_path / "home"
    venv_bin = home / ".console" / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    _stub(venv_bin / "slack-cli-agent", "exit 0\n")
    # Already installed from this repo, so the script must not run pip.
    (home / ".console" / "repo").write_text(str(REPO) + "\n", encoding="utf-8")
    # Stubs also sit first on PATH: a script that ignores the env override
    # still must not reach the real launchctl.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    record = tmp_path / "launchctl.기록"
    launchctl = _stub(bin_dir / "launchctl", f'echo "$@" >> "{record}"\nexit 0\n')
    lsof = _stub(
        bin_dir / "lsof",
        f'printf "%s" "{port_occupancy}"\n[ -n "{port_occupancy}" ]\n',
    )
    bots = json.dumps({"bots": [{"name": "guchipachi"}]})
    health = "echo '{\"ok\": true}'" if healthy else "exit 7"
    curl = _stub(
        bin_dir / "curl",
        f'case "$*" in\n  *health*) {health} ;;\n  *bots*) echo \'{bots}\' ;;\nesac\n',
    )
    return {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(home),
        "LAUNCHCTL": str(launchctl),
        "LSOF": str(lsof),
        "CURL": str(curl),
        "CONSOLE_HEALTH_TIMEOUT_SEC": "0.2",
        "CONSOLE_HEALTH_POLL_SEC": "0.1",
    }


def _profile(tmp_path: Path, *name: str) -> Path:
    d = tmp_path / "profiles"
    d.mkdir()
    (d / "example.example.json").write_text("{}", encoding="utf-8")
    for n in name:
        (d / f"{n}.json").write_text(json.dumps({"name": n}), encoding="utf-8")
    return d


def _runs(env: dict[str, str], *argument: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), *argument],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _launchctl_record(tmp_path: Path) -> str:
    path = tmp_path / "launchctl.기록"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_does_not_register_if_another_process_uses_the_port(tmp_path: Path) -> None:
    env = _prepare(tmp_path, port_occupancy="1160")
    env["CONSOLE_PROFILE_DIRS"] = str(_profile(tmp_path, "guchipachi"))

    done = _runs(env)

    assert done.returncode != 0
    assert "8787" in done.stderr and "1160" in done.stderr
    assert "bootstrap" not in _launchctl_record(tmp_path)


def test_does_not_register_directory_without_bot_profile(tmp_path: Path) -> None:
    env = _prepare(tmp_path)
    env["CONSOLE_PROFILE_DIRS"] = str(_profile(tmp_path))

    done = _runs(env)

    assert done.returncode != 0
    assert "프로필" in done.stderr
    assert "bootstrap" not in _launchctl_record(tmp_path)


def test_health_without_response_ends_as_failure(tmp_path: Path) -> None:
    env = _prepare(tmp_path, healthy=False)
    env["CONSOLE_PROFILE_DIRS"] = str(_profile(tmp_path, "guchipachi"))

    done = _runs(env, "8790")

    assert done.returncode != 0
    assert "기동 확인 실패" in done.stderr
    # A job left registered after a failed check keeps restarting on bind errors.
    record = _launchctl_record(tmp_path).splitlines()
    assert "bootstrap" in record[-2] and record[-1].startswith("bootout")


def test_when_normal_it_passes_the_profile_directory_and_outputs_the_bot_list(tmp_path: Path) -> None:
    env = _prepare(tmp_path)
    profiles = _profile(tmp_path, "guchipachi")
    extra = tmp_path / "more"
    extra.mkdir()
    (extra / "deagent.json").write_text("{}", encoding="utf-8")
    env["CONSOLE_PROFILE_DIRS"] = f"{profiles}:{extra}"

    done = _runs(env, "8790")

    assert done.returncode == 0, done.stderr
    assert "guchipachi" in done.stdout
    assert "http://127.0.0.1:8790/" in done.stdout
    run_sh = (Path(env["HOME"]) / ".console" / "run.sh").read_text(encoding="utf-8")
    assert f'--profile-dir "{profiles}"' in run_sh
    assert f'--profile-dir "{extra}"' in run_sh
    assert "bootstrap" in _launchctl_record(tmp_path)


PINNED = (REPO / ".python-version").read_text(encoding="utf-8").strip()
MINOR = ".".join(PINNED.split(".")[:2])


def _fake_interpreter(path: Path, version: str) -> Path:
    """Answers the version probe, and `-m venv DIR` leaves a venv that records its maker."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (
        f'if [ "$2" = "-c" ]; then echo {version}; exit 0; fi\n'
        'mkdir -p "$3/bin"\n'
        'echo "$0" > "$3/made-by"\n'
        'for f in pip python slack-cli-agent; do printf "#!/bin/sh\\nexit 0\\n" > "$3/bin/$f"; '
        'chmod +x "$3/bin/$f"; done\n'
    )
    return _stub(path, body)


def _without_venv(tmp_path: Path) -> dict[str, str]:
    env = _prepare(tmp_path)
    shutil.rmtree(Path(env["HOME"]) / ".console")
    env["CONSOLE_PROFILE_DIRS"] = str(_profile(tmp_path, "guchipachi"))
    env["SCA_BREW_PREFIX"] = str(tmp_path / "brew")
    return env


def _maker(env: dict[str, str]) -> str:
    return (Path(env["HOME"]) / ".console" / "venv" / "made-by").read_text(encoding="utf-8").strip()


def test_new_venv_is_built_by_the_pinned_interpreter_on_path(tmp_path: Path) -> None:
    env = _without_venv(tmp_path)
    wanted = _fake_interpreter(tmp_path / "bin" / f"python{MINOR}", PINNED)

    done = _runs(env, "8790")

    assert done.returncode == 0, done.stderr
    assert _maker(env).startswith(str(wanted))


def test_an_unlinked_homebrew_interpreter_is_found(tmp_path: Path) -> None:
    env = _without_venv(tmp_path)
    keg = tmp_path / "brew" / "opt" / f"python@{MINOR}" / "bin" / f"python{MINOR}"
    wanted = _fake_interpreter(keg, PINNED)

    done = _runs(env, "8790")

    assert done.returncode == 0, done.stderr
    assert _maker(env).startswith(str(wanted))


def test_another_version_is_refused_and_nothing_is_registered(tmp_path: Path) -> None:
    env = _without_venv(tmp_path)
    env["SCA_PYTHON"] = str(_fake_interpreter(tmp_path / "other-python", "3.0.0"))

    done = _runs(env, "8790")

    assert done.returncode != 0
    assert PINNED in done.stderr
    assert not (Path(env["HOME"]) / ".console" / "venv").exists()
    assert "bootstrap" not in _launchctl_record(tmp_path)
