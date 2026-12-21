"""The deploy script: its file names, and how it moves the ops checkout.

What it can hold: the script parses, it is runnable, and the two file names it
shares with the running bot - the restart marker and the deploy target record -
are the ones the code reads. A name drifting apart on one side would leave the
deploy writing a file nobody looks at, which looks exactly like a deploy that
worked.

The move is run on throwaway clones up to the restart step: a commit only the
ops branch reaches stops it, and otherwise the checkout lands on a local main
with the hooks and no upstream.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from slack_cli_agent.config.paths import StatePaths

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "deploy.sh"


def test_script_is_executable_and_parses() -> None:
    assert SCRIPT.is_file()
    assert SCRIPT.stat().st_mode & 0o111
    done = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_writes_the_file_names_the_bot_reads(tmp_path: Path) -> None:
    paths = StatePaths(root=tmp_path)
    body = SCRIPT.read_text(encoding="utf-8")
    for path in (paths.deploy_target, paths.apply_requests[0]):
        assert f'dir/{path.name}"' in body


def test_unknown_argument_fails_without_touching_anything(tmp_path: Path) -> None:
    done = subprocess.run(
        ["bash", str(SCRIPT), "--bogus"],
        capture_output=True,
        text=True,
        timeout=60,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )
    assert done.returncode != 0
    assert "모르는 인자" in done.stdout
    assert list(tmp_path.iterdir()) == []


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=60, check=True
    )
    return done.stdout.strip()


def _build_template(root: Path) -> str:
    """origin, a dev clone carrying the scripts, and an ops clone on a branch one local commit ahead."""
    (root / ".gitconfig").write_text(
        "[user]\n\tname = t\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n",
        encoding="utf-8",
    )
    origin = root / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, timeout=60)
    dev = root / "dev"
    subprocess.run(["git", "clone", "-q", str(origin), str(dev)], check=True, timeout=60)
    (dev / "scripts").mkdir()
    (dev / "scripts" / "deploy.sh").write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    remote_script = SCRIPT.with_name("deploy-remote.sh")
    (dev / "scripts" / remote_script.name).write_text(remote_script.read_text(encoding="utf-8"), encoding="utf-8")
    _git(dev, "add", ".")
    _git(dev, "commit", "-q", "-m", "c1")
    _git(dev, "push", "-q", "origin", "HEAD:main")
    trunk = _git(dev, "rev-parse", "HEAD")
    ops = root / "ops"
    subprocess.run(["git", "clone", "-q", str(origin), str(ops)], check=True, timeout=60)
    _git(ops, "checkout", "-q", "-b", "deploy")
    (ops / "local.txt").write_text("x", encoding="utf-8")
    _git(ops, "add", ".")
    _git(ops, "commit", "-q", "-m", "ops only")
    return trunk


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    root = tmp_path_factory.mktemp("deploy-template")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(root))
        patch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        trunk = _build_template(root)
    return root, trunk


_TEMPLATE: list[tuple[Path, str]] = []


@pytest.fixture(autouse=True)
def _use_template(template: tuple[Path, str]) -> None:
    """Expose the module template to _checkouts without threading it through every test."""
    _TEMPLATE[:] = [template]


def _checkouts(tmp_path: Path) -> tuple[Path, Path, str]:
    """A dev clone carrying this script, and an ops clone on a branch one local commit ahead."""
    root, trunk = _TEMPLATE[0]
    shutil.copytree(root, tmp_path, symlinks=True, dirs_exist_ok=True)
    for repo in ("dev", "ops"):
        config = tmp_path / repo / ".git" / "config"
        config.write_text(config.read_text(encoding="utf-8").replace(str(root), str(tmp_path)), encoding="utf-8")
    return tmp_path / "dev", tmp_path / "ops", trunk


def _deploy(
    tmp_path: Path, dev: Path, ops: Path, target: str, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "DEPLOY_OPS_DIR": str(ops),
        "DEPLOY_STATE_DIR": str(state),
        "DEPLOY_UV": "true",
        "LAUNCHCTL": "true",
        "DEPLOY_SUPERVISOR_SETTLE_SEC": "0",
        "DEPLOY_CONFIRM_TIMEOUT_SEC": "0",
        **(extra_env or {}),
    }
    return subprocess.run(
        ["bash", str(dev / "scripts" / "deploy.sh"), "--to", target],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )


def _identity(tmp_path: Path) -> None:
    (tmp_path / ".gitconfig").write_text(
        "[user]\n\tname = t\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n",
        encoding="utf-8",
    )


@pytest.mark.slow
def test_refuses_to_drop_an_ops_commit_no_other_ref_reaches(tmp_path: Path, monkeypatch) -> None:
    _identity(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    dev, ops, trunk = _checkouts(tmp_path)
    stray = _git(ops, "rev-parse", "HEAD")

    done = _deploy(tmp_path, dev, ops, trunk)

    assert done.returncode != 0
    assert stray[:7] in done.stdout
    assert "4 단계" in done.stdout
    assert _git(ops, "rev-parse", "HEAD") == stray


@pytest.mark.slow
def test_moves_ops_onto_local_main_with_the_hooks(tmp_path: Path, monkeypatch) -> None:
    _identity(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    dev, ops, trunk = _checkouts(tmp_path)
    _git(ops, "tag", "kept", "HEAD")

    _deploy(tmp_path, dev, ops, trunk)

    assert _git(ops, "rev-parse", "HEAD") == trunk
    assert _git(ops, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(ops, "config", "core.hooksPath") == ".beads/hooks"
    assert _git(ops, "branch", "--list", "deploy") == ""
    upstream = subprocess.run(
        ["git", "-C", str(ops), "rev-parse", "--abbrev-ref", "main@{upstream}"],
        capture_output=True, text=True, timeout=60,
    )
    assert upstream.returncode != 0


def test_never_pushes_a_deploy_branch() -> None:
    body = SCRIPT.read_text(encoding="utf-8")
    assert "refs/heads/deploy" not in body
    assert not re.search(r"\b(ops|dev|git)\b[^\n]*\bpush\b", body)


def _fake_bot(home: Path, name: str, install_root: Path) -> Path:
    """A state directory whose venv python reports `install_root` as its install."""
    bot = home / f".{name}"
    bin_dir = bot / "venv" / "bin"
    bin_dir.mkdir(parents=True)
    python = bin_dir / "python"
    python.write_text(f"#!/bin/sh\ncat >/dev/null\necho {install_root}\n", encoding="utf-8")
    python.chmod(0o755)
    return bot


@pytest.mark.slow
def test_every_bot_installed_from_ops_gets_the_record_and_marker(tmp_path: Path, monkeypatch) -> None:
    _identity(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    dev, ops, trunk = _checkouts(tmp_path)
    _git(ops, "tag", "kept", "HEAD")
    sharing = _fake_bot(tmp_path, "peer", ops)
    elsewhere = _fake_bot(tmp_path, "other", tmp_path / "somewhere")

    done = _deploy(tmp_path, dev, ops, trunk)

    assert "peer" in done.stdout
    assert f'"head": "{trunk}"' in (sharing / "deploy-target.json").read_text(encoding="utf-8")
    assert (sharing / "apply-request").is_file()
    assert not (elsewhere / "deploy-target.json").exists()
    assert not (elsewhere / "apply-request").exists()


@pytest.mark.slow
def test_only_the_requesting_bot_marker_names_the_request_thread(tmp_path: Path, monkeypatch) -> None:
    """Another bot's token cannot post into the requesting turn's thread, so a
    peer's marker must not name it (channel_not_found in its supervisor)."""
    _identity(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    dev, ops, trunk = _checkouts(tmp_path)
    _git(ops, "tag", "kept", "HEAD")
    peer = _fake_bot(tmp_path, "peer", ops)

    done = _deploy(tmp_path, dev, ops, trunk, extra_env={"TURN_ID": "C0ADMIN:111.2"})

    own = (tmp_path / "state" / "apply-request").read_text(encoding="utf-8").splitlines()
    theirs = (peer / "apply-request").read_text(encoding="utf-8").splitlines()
    assert own[1] == "C0ADMIN:111.2", done.stdout
    assert theirs[1] == "unknown"


def _remote(tmp_path: Path, dev: Path) -> tuple[Path, Path, str]:
    """A remote checkout cloned at the trunk, a bot dir there, and a newer trunk commit to deploy."""
    remote = tmp_path / "remote"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "origin.git"), str(remote)], check=True, timeout=60)
    (dev / "next.txt").write_text("y", encoding="utf-8")
    _git(dev, "add", ".")
    _git(dev, "commit", "-q", "-m", "c2")
    _git(dev, "push", "-q", "origin", "HEAD:main")
    bot = tmp_path / "remote_home" / ".far"
    bot.mkdir(parents=True)
    config = tmp_path / ".config" / "slack-cli-agent"
    config.mkdir(parents=True)
    # The prefix stands in for ssh: it starts the shell the remote script runs in.
    (config / "deploy-remotes").write_text(
        f"# test host\nenv SYSTEMCTL=true | {remote} | {bot}\n", encoding="utf-8"
    )
    return remote, bot, _git(dev, "rev-parse", "HEAD")


@pytest.mark.slow
def test_a_remote_checkout_moves_and_its_bots_get_the_record_and_marker(tmp_path: Path, monkeypatch) -> None:
    _identity(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    dev, ops, _ = _checkouts(tmp_path)
    _git(ops, "tag", "kept", "HEAD")
    remote, bot, target = _remote(tmp_path, dev)

    done = _deploy(tmp_path, dev, ops, target)

    assert _git(remote, "rev-parse", "HEAD") == target, done.stdout
    assert _git(remote, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert f'"head": "{target}"' in (bot / "deploy-target.json").read_text(encoding="utf-8")
    assert (bot / "apply-request").is_file()


@pytest.mark.slow
def test_a_dirty_remote_stops_the_deploy_before_any_checkout_moves(tmp_path: Path, monkeypatch) -> None:
    _identity(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    dev, ops, _ = _checkouts(tmp_path)
    _git(ops, "tag", "kept", "HEAD")
    ops_head = _git(ops, "rev-parse", "HEAD")
    remote, bot, target = _remote(tmp_path, dev)
    remote_head = _git(remote, "rev-parse", "HEAD")
    (remote / "next.txt").write_text("edited by hand", encoding="utf-8")
    _git(remote, "add", "next.txt")

    done = _deploy(tmp_path, dev, ops, target)

    assert done.returncode != 0
    assert "커밋하지 않은 변경" in done.stdout
    assert _git(remote, "rev-parse", "HEAD") == remote_head
    assert _git(ops, "rev-parse", "HEAD") == ops_head
    assert not (bot / "apply-request").exists()
