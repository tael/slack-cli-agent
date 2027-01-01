"""scripts/autosync.sh on throwaway clones: it moves the checkout to origin/main
once the checks passed, records the target for every bot installed from it,
falls back to a restart marker for a bot left behind, and leaves the checkout
alone when a rollback is pinned or it holds a commit origin/main lacks."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

from slack_cli_agent.core.timezones import KST

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "autosync.sh"
REGISTER_ISSUE_MANAGER = Path(__file__).resolve().parents[2] / "tools" / "register-issue-manager.sh"
REGISTER_AUTOSYNC = Path(__file__).resolve().parents[2] / "tools" / "register-autosync.sh"
GATE = Path(__file__).resolve().parents[2] / "tools" / "require_checks.sh"


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=60, check=True)
    return done.stdout.strip()


def _build_template(root: Path) -> tuple[str, str]:
    """origin, a dev clone and an ops clone that is one commit behind origin/main."""
    (root / ".gitconfig").write_text(
        "[user]\n\tname = t\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n", encoding="utf-8"
    )
    origin = root / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, timeout=60)
    dev = root / "dev"
    subprocess.run(["git", "clone", "-q", str(origin), str(dev)], check=True, timeout=60)
    (dev / "scripts").mkdir()
    (dev / "scripts" / "autosync.sh").write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    _git(dev, "add", ".")
    _git(dev, "commit", "-q", "-m", "c1")
    _git(dev, "push", "-q", "origin", "HEAD:main")
    old = _git(dev, "rev-parse", "HEAD")
    subprocess.run(["git", "clone", "-q", str(origin), str(root / "ops")], check=True, timeout=60)
    (dev / "next.txt").write_text("y", encoding="utf-8")
    _git(dev, "add", ".")
    _git(dev, "commit", "-q", "-m", "c2")
    _git(dev, "push", "-q", "origin", "HEAD:main")
    return old, _git(dev, "rev-parse", "HEAD")


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str, str]:
    root = tmp_path_factory.mktemp("autosync-template")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(root))
        patch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        old, new = _build_template(root)
    return root, old, new


_TEMPLATE: list[tuple[Path, str, str]] = []


@pytest.fixture(autouse=True)
def _use_template(template: tuple[Path, str, str]) -> None:
    """Expose the module template to _setup without threading it through every test."""
    _TEMPLATE[:] = [template]


def _setup(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """An ops clone one commit behind origin/main, and a bot installed from it."""
    root, old, new = _TEMPLATE[0]
    shutil.copytree(root, tmp_path, symlinks=True, dirs_exist_ok=True)
    for repo in ("dev", "ops"):
        config = tmp_path / repo / ".git" / "config"
        config.write_text(config.read_text(encoding="utf-8").replace(str(root), str(tmp_path)), encoding="utf-8")
    ops = tmp_path / "ops"
    bot = tmp_path / ".bot"
    (bot / "venv" / "bin").mkdir(parents=True)
    python = bot / "venv" / "bin" / "python"
    python.write_text(f"#!/bin/sh\ncat >/dev/null\necho {ops}\n", encoding="utf-8")
    python.chmod(0o755)
    return ops, bot, old, new


def _push_commit(tmp_path: Path, name: str) -> str:
    dev = tmp_path / "dev"
    (dev / f"{name}.txt").write_text(name, encoding="utf-8")
    _git(dev, "add", ".")
    _git(dev, "commit", "-q", "-m", name)
    _git(dev, "push", "-q", "origin", "HEAD:main")
    return _git(dev, "rev-parse", "HEAD")


def _verdicts(tmp_path: Path, by_commit: dict[str, str]) -> str:
    """A checks command that answers per commit, and pending for any other."""
    script = tmp_path / "verdicts.sh"
    arms = "".join(f"  {sha}) printf {verdict};;\n" for sha, verdict in by_commit.items())
    script.write_text(f'#!/bin/sh\ncase "$1" in\n{arms}  *) printf pending;;\nesac\n', encoding="utf-8")
    script.chmod(0o755)
    return f"{script}"


def _bash(script: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(script), *args], capture_output=True, text=True, timeout=120, env=env)


def _run(
    tmp_path: Path,
    ops: Path,
    checks: str = "success",
    stale_sec: str = "3600",
    launchctl: str = "true",
    checks_cmd: str | None = None,
    lsof: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "AUTOSYNC_CHECKS_CMD": checks_cmd or f"printf {checks}",
        "AUTOSYNC_STALE_SEC": stale_sec,
        "LAUNCHCTL": launchctl,
        "SYSTEMCTL": launchctl,
        **({"LSOF": lsof} if lsof else {}),
    }
    return _bash(ops / "scripts" / "autosync.sh", env)


def _run_real_checks(tmp_path: Path, ops: Path, path: str) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(tmp_path),
        "PATH": path,
        "GIT_CONFIG_NOSYSTEM": "1",
        "LAUNCHCTL": "true",
        "SYSTEMCTL": "true",
    }

    return _bash(ops / "scripts" / "autosync.sh", env)


def _boot(bot: Path, head: str) -> None:
    for role in ("worker", "ingress"):
        (bot / f"{role}.boot.json").write_text(json.dumps({"head": head}), encoding="utf-8")


@pytest.mark.slow
def test_moves_to_origin_main_and_records_the_target(tmp_path: Path) -> None:
    ops, bot, old, new = _setup(tmp_path)
    _boot(bot, old)

    done = _run(tmp_path, ops)

    assert done.returncode == 0, done.stdout + done.stderr
    assert _git(ops, "rev-parse", "HEAD") == new
    assert json.loads((bot / "deploy-target.json").read_text(encoding="utf-8")) == {
        "head": new,
        "source": "origin/main",
    }
    assert not (bot / "apply-request").exists()


@pytest.mark.slow
def test_waits_while_the_checks_are_pending(tmp_path: Path) -> None:
    ops, bot, old, _ = _setup(tmp_path)

    _run(tmp_path, ops, checks="pending")

    assert _git(ops, "rev-parse", "HEAD") == old
    assert not (bot / "deploy-target.json").exists()


def _fake_gh_without_runs(tmp_path: Path) -> Path:
    """A gh that names all-green as required and has no check run for any commit yet."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "gh"
    fake.write_text(
        "#!/bin/sh\n"
        'case "$2" in\n'
        "  *protection) echo all-green ;;\n"
        "  *check-runs) ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return bindir


@pytest.mark.slow
def test_a_commit_whose_checks_have_not_started_waits_instead_of_failing(tmp_path: Path) -> None:
    ops, bot, old, _ = _setup(tmp_path)
    _boot(bot, old)
    (ops / "tools").mkdir()
    (ops / "tools" / "require_checks.sh").write_text(GATE.read_text(encoding="utf-8"), encoding="utf-8")
    bindir = _fake_gh_without_runs(tmp_path)

    done = _run_real_checks(tmp_path, ops, f"{bindir}:/usr/bin:/bin")

    assert done.returncode == 0, done.stdout + done.stderr
    assert "진행 중" in done.stdout
    assert "통과하지 않아" not in done.stdout
    assert _git(ops, "rev-parse", "HEAD") == old


# Serves check runs as GitHub does: filtered by check_name, then cut to one page of 30 by default.
FAKE_CURL = """\
#!/usr/bin/env python3
import json, pathlib, sys
from urllib.parse import parse_qsl, urlsplit

fields = {}
for i, arg in enumerate(sys.argv):
    if arg.startswith("https://"):
        fields.update(parse_qsl(urlsplit(arg).query))
    elif arg in ("-d", "--data-urlencode"):
        fields.update([sys.argv[i + 1].split("=", 1)])
runs = json.loads(pathlib.Path(__file__).with_name("runs.json").read_text())
runs = [r for r in runs if fields.get("check_name", r["name"]) == r["name"]]
print(json.dumps({"total_count": len(runs), "check_runs": runs[: int(fields.get("per_page", 30))]}))
"""


def _path_without_gh(tmp_path: Path, check_runs: list[dict[str, object]]) -> Path:
    """The system commands minus gh, which CI images keep in /usr/bin, and a curl answering with check_runs."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for source in (Path("/usr/bin"), Path("/bin")):
        for command in source.iterdir():
            link = bindir / command.name
            if command.name not in ("gh", "curl") and not link.is_symlink():
                link.symlink_to(command)
    (bindir / "runs.json").write_text(json.dumps(check_runs), encoding="utf-8")
    fake = bindir / "curl"
    fake.write_text(FAKE_CURL, encoding="utf-8")
    fake.chmod(0o755)
    return bindir


def _check_run(name: str, conclusion: str | None, started_at: str = "2026-01-01T00:00:00Z") -> dict[str, object]:
    return {"name": name, "conclusion": conclusion, "started_at": started_at}


@pytest.mark.slow
@pytest.mark.parametrize(
    ("required_runs", "moves", "message"),
    [
        ([_check_run("all-green", "success")], True, "->"),
        ([], False, "진행 중"),
        ([_check_run("all-green", None)], False, "진행 중"),
        ([_check_run("all-green", "failure")], False, "통과하지 않아"),
        (
            [_check_run("all-green", "success"), _check_run("all-green", "failure", "2026-01-02T00:00:00Z")],
            False,
            "통과하지 않아",
        ),
    ],
    ids=["passed", "missing", "running", "failed", "failed-rerun"],
)
def test_without_gh_the_required_check_decides_past_the_first_page(
    tmp_path: Path, required_runs: list[dict[str, object]], moves: bool, message: str
) -> None:
    ops, bot, old, new = _setup(tmp_path)
    _boot(bot, old)
    bindir = _path_without_gh(tmp_path, [_check_run("notify", "success")] * 120 + required_runs)

    done = _run_real_checks(tmp_path, ops, str(bindir))

    assert message in done.stdout, done.stdout + done.stderr
    assert _git(ops, "rev-parse", "HEAD") == (new if moves else old)


@pytest.mark.slow
def test_a_bot_left_behind_gets_a_restart_marker(tmp_path: Path) -> None:
    ops, bot, old, new = _setup(tmp_path)
    _boot(bot, old)

    _run(tmp_path, ops, stale_sec="0")

    assert new[:7] in (bot / "apply-request").read_text(encoding="utf-8")


@pytest.mark.slow
def test_restarts_the_supervisor_once_every_bot_runs_the_commit(tmp_path: Path) -> None:
    ops, bot, _, new = _setup(tmp_path)
    _boot(bot, new)

    first = _run(tmp_path, ops)
    second = _run(tmp_path, ops)

    assert "감독을" in first.stdout
    assert "감독을" not in second.stdout
    assert (tmp_path / ".local" / "state" / "sca-autosync" / "supervisor-bot").read_text().strip() == new


def _service_manager_failing_bot_restart(tmp_path: Path) -> tuple[str, Path]:
    """A launchctl/systemctl that fails to restart .bot's supervisor while the returned file exists."""
    broken = tmp_path / "restart-broken"
    broken.touch()
    script = tmp_path / "service-manager.sh"
    script.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f"  kickstart*local.bot.* | restart*local.bot.*) [ ! -e {broken} ];;\n"
        "esac\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return str(script), broken


@pytest.mark.slow
def test_a_failed_supervisor_restart_is_retried_without_holding_other_bots(tmp_path: Path) -> None:
    ops, bot, _, new = _setup(tmp_path)
    _boot(bot, new)
    shutil.copytree(bot, tmp_path / ".other")
    manager, broken = _service_manager_failing_bot_restart(tmp_path)
    state = tmp_path / ".local" / "state" / "sca-autosync"

    failed = _run(tmp_path, ops, launchctl=manager)

    assert "bot 감독 재기동 실패" in failed.stdout
    assert "bot 감독을" not in failed.stdout
    assert not (state / "supervisor-bot").exists()
    assert (state / "supervisor-other").read_text(encoding="utf-8").strip() == new

    broken.unlink()
    retried = _run(tmp_path, ops, launchctl=manager)

    assert "bot 감독을" in retried.stdout
    assert "other 감독을" not in retried.stdout
    assert (state / "supervisor-bot").read_text(encoding="utf-8").strip() == new


@pytest.mark.slow
def test_a_pinned_rollback_keeps_the_checkout(tmp_path: Path) -> None:
    ops, bot, old, _ = _setup(tmp_path)
    (bot / "deploy-target.json").write_text(json.dumps({"head": old, "source": "rollback"}), encoding="utf-8")

    done = _run(tmp_path, ops)

    assert _git(ops, "rev-parse", "HEAD") == old
    assert "롤백 고정" in done.stdout


@pytest.mark.slow
def test_a_commit_origin_main_lacks_stops_the_sync(tmp_path: Path) -> None:
    ops, _, _, _ = _setup(tmp_path)
    (ops / "local.txt").write_text("x", encoding="utf-8")
    _git(ops, "add", ".")
    _git(ops, "commit", "-q", "-m", "ops only")
    stray = _git(ops, "rev-parse", "HEAD")

    done = _run(tmp_path, ops)

    assert done.returncode != 0
    assert _git(ops, "rev-parse", "HEAD") == stray
    assert stray[:7] in done.stdout


@pytest.mark.slow
def test_a_bot_without_a_registered_supervisor_is_left_out(tmp_path: Path) -> None:
    ops, bot, old, _ = _setup(tmp_path)
    _boot(bot, old)

    _run(tmp_path, ops, stale_sec="0", launchctl="false")

    assert not (bot / "deploy-target.json").exists()
    assert not (bot / "apply-request").exists()


@pytest.mark.slow
def test_a_running_bot_without_a_supervisor_is_reported_once(tmp_path: Path) -> None:
    ops, bot, old, _ = _setup(tmp_path)
    _boot(bot, old)

    first = _run(tmp_path, ops, launchctl="false")
    second = _run(tmp_path, ops, launchctl="false")

    assert "bot 감독이 등록되지 않아" in first.stdout
    assert "bot 감독이 등록되지 않아" not in second.stdout


@pytest.mark.slow
def test_a_venv_that_never_booted_a_bot_is_not_reported(tmp_path: Path) -> None:
    ops, _, _, _ = _setup(tmp_path)

    done = _run(tmp_path, ops, launchctl="false")

    assert "감독이 등록되지 않아" not in done.stdout


@pytest.mark.slow
def test_a_pending_head_moves_to_the_newest_commit_that_passed(tmp_path: Path) -> None:
    ops, bot, _, mid = _setup(tmp_path)
    head = _push_commit(tmp_path, "c3")
    cmd = _verdicts(tmp_path, {mid: "success", head: "pending"})

    done = _run(tmp_path, ops, checks_cmd=cmd)

    assert done.returncode == 0, done.stdout + done.stderr
    assert _git(ops, "rev-parse", "HEAD") == mid
    assert json.loads((bot / "deploy-target.json").read_text(encoding="utf-8"))["head"] == mid


@pytest.mark.slow
def test_a_failed_parent_is_skipped_for_a_passed_grandparent(tmp_path: Path) -> None:
    ops, bot, _, mid = _setup(tmp_path)
    failed = _push_commit(tmp_path, "c3")
    head = _push_commit(tmp_path, "c4")
    cmd = _verdicts(tmp_path, {mid: "success", failed: "failed", head: "pending"})

    _run(tmp_path, ops, checks_cmd=cmd)

    assert _git(ops, "rev-parse", "HEAD") == mid
    assert json.loads((bot / "deploy-target.json").read_text(encoding="utf-8"))["head"] == mid


@pytest.mark.slow
def test_a_passed_commit_above_a_failed_one_is_the_target(tmp_path: Path) -> None:
    ops, bot, _, mid = _setup(tmp_path)
    failed = _push_commit(tmp_path, "c3")
    green = _push_commit(tmp_path, "c4")
    head = _push_commit(tmp_path, "c5")
    cmd = _verdicts(tmp_path, {mid: "failed", failed: "failed", green: "success", head: "pending"})

    _run(tmp_path, ops, checks_cmd=cmd)

    assert _git(ops, "rev-parse", "HEAD") == green
    assert json.loads((bot / "deploy-target.json").read_text(encoding="utf-8"))["head"] == green


@pytest.mark.slow
def test_a_failed_head_falls_back_to_a_passed_ancestor(tmp_path: Path) -> None:
    ops, _, _, mid = _setup(tmp_path)
    head = _push_commit(tmp_path, "c3")
    cmd = _verdicts(tmp_path, {mid: "success", head: "failed"})

    _run(tmp_path, ops, checks_cmd=cmd)

    assert _git(ops, "rev-parse", "HEAD") == mid


@pytest.mark.slow
def test_no_passed_commit_in_the_range_keeps_the_checkout(tmp_path: Path) -> None:
    ops, bot, old, mid = _setup(tmp_path)
    head = _push_commit(tmp_path, "c3")
    cmd = _verdicts(tmp_path, {mid: "pending", head: "pending"})

    done = _run(tmp_path, ops, checks_cmd=cmd)

    assert _git(ops, "rev-parse", "HEAD") == old
    assert "진행 중" in done.stdout
    assert not (bot / "deploy-target.json").exists()


@pytest.mark.slow
def test_a_commit_already_deployed_is_never_a_target(tmp_path: Path) -> None:
    ops, _, old, mid = _setup(tmp_path)
    _git(ops, "pull", "-q", "--ff-only")
    assert _git(ops, "rev-parse", "HEAD") == mid
    head = _push_commit(tmp_path, "c3")
    cmd = _verdicts(tmp_path, {old: "success", head: "pending"})

    _run(tmp_path, ops, checks_cmd=cmd)

    assert _git(ops, "rev-parse", "HEAD") == mid


def _register_issue_manager(tmp_path: Path, checkout: Path) -> None:
    """The service file that checkout's register-issue-manager.sh writes on this platform."""
    tools = checkout / "tools"
    tools.mkdir(parents=True)
    register = tools / "register-issue-manager.sh"
    register.write_text(REGISTER_ISSUE_MANAGER.read_text(encoding="utf-8"), encoding="utf-8")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "SCA_HOST_ALIAS": "host-1"}
    done = _bash(register, env, "--print")
    assert done.returncode == 0, done.stderr
    unit = tmp_path / (
        "Library/LaunchAgents/local.sca-issue-manager.plist"
        if sys.platform == "darwin"
        else ".config/systemd/user/sca-issue-manager.service"
    )
    unit.parent.mkdir(parents=True)
    unit.write_text(done.stdout, encoding="utf-8")


@pytest.mark.slow
def test_a_host_with_only_the_issue_manager_follows_origin_main(tmp_path: Path) -> None:
    ops, bot, _, new = _setup(tmp_path)
    shutil.rmtree(bot)
    _register_issue_manager(tmp_path, ops)

    done = _run(tmp_path, ops)

    assert done.returncode == 0, done.stdout + done.stderr
    assert _git(ops, "rev-parse", "HEAD") == new


@pytest.mark.slow
def test_a_host_with_neither_bot_nor_issue_manager_keeps_the_checkout(tmp_path: Path) -> None:
    ops, bot, old, _ = _setup(tmp_path)
    shutil.rmtree(bot)

    _run(tmp_path, ops)

    assert _git(ops, "rev-parse", "HEAD") == old


@pytest.mark.slow
def test_an_issue_manager_of_another_checkout_does_not_move_this_one(tmp_path: Path) -> None:
    ops, bot, old, _ = _setup(tmp_path)
    shutil.rmtree(bot)
    _register_issue_manager(tmp_path, tmp_path / "elsewhere")

    _run(tmp_path, ops)

    assert _git(ops, "rev-parse", "HEAD") == old


@pytest.mark.slow
@pytest.mark.parametrize(
    ("uid", "unit_dir", "scope"),
    [("1000", ".config/systemd/user", "--user "), ("0", None, "")],
    ids=["user", "root"],
)
def test_on_linux_autosync_registers_in_the_scope_of_the_user(
    tmp_path: Path, uid: str, unit_dir: str | None, scope: str
) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls"
    fakes = {"uname": "echo Linux", "id": f"echo {uid}", "systemctl": f'echo "$*" >> {calls}'}
    for name, body in fakes.items():
        (bindir / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (bindir / name).chmod(0o755)
    register = tmp_path / "tools" / "register-autosync.sh"
    register.parent.mkdir()
    system_dir = tmp_path / "system"
    system_dir.mkdir()
    register.write_text(
        REGISTER_AUTOSYNC.read_text(encoding="utf-8").replace("/etc/systemd/system", str(system_dir)), encoding="utf-8"
    )
    env = {"HOME": str(tmp_path), "PATH": f"{bindir}:/usr/bin:/bin"}

    done = _bash(register, env)

    assert done.returncode == 0, done.stdout + done.stderr
    service = (tmp_path / unit_dir if unit_dir else system_dir) / "sca-autosync.service"
    assert f"ExecStart=/bin/bash {tmp_path}/scripts/autosync.sh" in service.read_text(encoding="utf-8")
    assert calls.read_text(encoding="utf-8").splitlines() == [
        f"{scope}daemon-reload",
        f"{scope}enable --now sca-autosync.timer",
    ]


def _leave_lock(ops: Path, age_sec: int, content: str = "") -> Path:
    lock = ops / ".git" / "index.lock"
    lock.write_text(content, encoding="utf-8")
    created = time.time() - age_sec
    os.utime(lock, (created, created))
    return lock


def _created_text(lock: Path) -> str:
    return datetime.fromtimestamp(lock.stat().st_mtime, KST).strftime("%Y-%m-%d %H:%M:%S KST")


def _fake_lsof(tmp_path: Path, body: str) -> str:
    fake = tmp_path / "fake-lsof"
    fake.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    fake.chmod(0o755)
    return str(fake)


@pytest.mark.slow
def test_an_old_empty_lock_nobody_holds_is_moved_aside_and_the_checkout_moves(tmp_path: Path) -> None:
    ops, bot, old, new = _setup(tmp_path)
    _boot(bot, old)
    lock = _leave_lock(ops, age_sec=3600)
    created = _created_text(lock)

    done = _run(tmp_path, ops, lsof=_fake_lsof(tmp_path, "exit 1"))

    assert _git(ops, "rev-parse", "HEAD") == new, done.stdout + done.stderr
    assert created in done.stdout
    assert "보유 프로세스 없음" in done.stdout
    assert not lock.exists()
    assert len(list((tmp_path / ".local" / "state" / "sca-autosync").glob("index.lock.*"))) == 1


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("lsof", path="/usr/bin:/bin:/usr/sbin") is None, reason="lsof 없음")
def test_a_lock_a_process_holds_open_is_left_alone(tmp_path: Path) -> None:
    ops, bot, old, _ = _setup(tmp_path)
    _boot(bot, old)
    lock = _leave_lock(ops, age_sec=3600)

    with lock.open():
        done = _run(tmp_path, ops)

    assert lock.exists()
    assert _git(ops, "rev-parse", "HEAD") == old
    assert _created_text(lock) in done.stdout
    assert f"보유 프로세스 있음(PID {os.getpid()})" in done.stdout
    assert not (bot / "deploy-target.json").exists()


@pytest.mark.slow
@pytest.mark.parametrize(
    ("age_sec", "content", "lsof_body", "message"),
    [
        (3600, "", "echo 4242", "보유 프로세스 있음(PID 4242)"),
        (3600, "", "echo broken >&2; exit 1", "보유 프로세스 확인 못 함"),
        (3600, "index", "exit 1", "보유 프로세스 없음"),
        (0, "", "exit 1", "다음 회차에 다시 본다"),
    ],
    ids=["held", "unknown", "not-empty", "recent"],
)
def test_any_other_lock_stays_and_stops_the_move(
    tmp_path: Path, age_sec: int, content: str, lsof_body: str, message: str
) -> None:
    ops, bot, old, _ = _setup(tmp_path)
    _boot(bot, old)
    lock = _leave_lock(ops, age_sec, content)

    done = _run(tmp_path, ops, lsof=_fake_lsof(tmp_path, lsof_body))

    assert lock.read_text(encoding="utf-8") == content
    assert message in done.stdout
    assert _git(ops, "rev-parse", "HEAD") == old
    notice = tmp_path / ".local" / "state" / "sca-autosync" / "last-notice"
    assert notice.exists() == (age_sec > 0)
