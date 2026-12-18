"""The hook, the push gate and CI must reach the same checks through tools/checks.sh.

Reading the callers for a phrase says nothing about what they end up running. Each
caller is executed here with a recording stand-in for uv, and the commands it
issued are compared with what tools/checks.sh issues when called directly.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CHECKS = REPO_ROOT / "tools" / "checks.sh"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "tests.yml"
PRE_COMMIT = REPO_ROOT / ".beads" / "hooks" / "pre-commit"
PREPUSH = REPO_ROOT / "tools" / "prepush-tests.sh"

SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
TOOL_NAMES = (
    "ruff",
    "mypy",
    "pytest",
    "check_comments",
    "check_identifiers",
    "check_kst",
    "check_atomic_write",
    "check_complexity",
    "check_module_length",
    "check_blocked_literals",
)
POLICY_CHECKERS = (
    "check_kst",
    "check_atomic_write",
    "check_complexity",
    "check_module_length",
    "check_test_waits",
    "check_args_and_imports",
    "check_import_cycles",
    "check_blocked_literals",
)


def _recording_uv(tmp_path: Path) -> tuple[Path, Path]:
    """A fresh bin directory per call, so recorded calls never mix across runs."""
    workdir = Path(tempfile.mkdtemp(dir=tmp_path))
    bindir = workdir / "bin"
    bindir.mkdir()
    log = workdir / "uv-calls.log"
    script = bindir / "uv"
    script.write_text(
        '#!/bin/sh\necho "$*" >> "$UV_CALL_LOG"\n'
        'echo "$1|$UV_PROJECT_ENVIRONMENT" >> "$UV_CALL_LOG.env"\n'
        '[ "$1 $2" = "python find" ] && exit "${UV_PYTHON_FIND_STATUS:-1}"\nexit 0\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return bindir, log


def _env(bindir: Path, log: Path) -> dict[str, str]:
    # CI sets SCA_PYTEST_* on the job itself, so the checks.sh under test would
    # otherwise inherit the runner's choice instead of the case each test sets.
    env = {
        key: value
        for key, value in os.environ.items()
        if key != "SKIP_PREPUSH_TESTS" and not key.startswith("SCA_PYTEST_")
    }
    env["PATH"] = f"{bindir}:{SYSTEM_PATH}"
    env["UV_CALL_LOG"] = str(log)
    env.pop("UV_PROJECT_ENVIRONMENT", None)
    return env


def _calls(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _run(argv: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=60)


# printf, not echo: dash echo swallows an "-n" argument.
UV_ARGV_LOGGER = '#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done > "$UV_CALL_LOG"\n'


def _direct(tmp_path: Path, name: str, *args: str) -> list[str]:
    bindir, log = _recording_uv(tmp_path)
    done = _run([str(CHECKS), name, *args], cwd=REPO_ROOT, env=_env(bindir, log))
    assert done.returncode == 0, done.stdout + done.stderr
    return _calls(log)


def _static_gates(tmp_path: Path) -> list[str]:
    return [call for name in ("lint", "comments", "identifiers", "type") for call in _direct(tmp_path, name)]


def _workflow_commands() -> list[str]:
    text = WORKFLOW.read_text(encoding="utf-8")
    return [match.group(1).strip() for match in re.finditer(r"^\s+run: (?!>-|\|)(.+)$", text, re.MULTILINE)]


def _checks_commands() -> list[str]:
    return [command for command in _workflow_commands() if command.startswith("tools/checks.sh ")]


def test_lint_runs_the_full_rule_set_over_src_tests_and_tools(tmp_path: Path) -> None:
    (call,) = _direct(tmp_path, "lint")
    assert "ruff check" in call
    assert "--select" not in call and "--ignore" not in call
    assert {"src", "tests", "tools"} <= set(call.split())


def test_every_subcommand_issues_a_command(tmp_path: Path) -> None:
    for name in ("lint", "type", "comments", "identifiers", "literals"):
        assert len(_direct(tmp_path, name)) == 1, name


def test_policy_runs_every_policy_checker_directly(tmp_path: Path) -> None:
    calls = _direct(tmp_path, "policy")
    assert len(calls) == len(POLICY_CHECKERS)
    for checker, call in zip(POLICY_CHECKERS, calls, strict=True):
        assert f"tools/{checker}.py" in call


def test_workflows_runs_actionlint_and_zizmor_over_the_workflow_directory(tmp_path: Path) -> None:
    actionlint, zizmor = _direct(tmp_path, "workflows")
    assert actionlint.startswith("tool run --from actionlint-py==") and actionlint.endswith(" actionlint")
    assert zizmor.startswith("tool run --from zizmor==") and zizmor.endswith(".github/workflows")


def test_shell_runs_shellcheck_over_the_tracked_scripts_and_hooks(tmp_path: Path) -> None:
    (call,) = _direct(tmp_path, "shell")
    assert call.startswith("tool run --from shellcheck-py==")
    assert {"tools/checks.sh", ".beads/hooks/pre-commit"} <= set(call.split())


@pytest.mark.parametrize("name", ["workflows", "shell"])
def test_a_finding_fails_the_subcommand_and_an_absent_tool_exits_69(tmp_path: Path, name: str) -> None:
    bindir, log = _recording_uv(tmp_path)
    uv = bindir / "uv"
    uv.write_text(
        '#!/bin/sh\necho "$*" >> "$UV_CALL_LOG"\ncase "$*" in *version*) exit 0;; esac\nexit 1\n', encoding="utf-8"
    )
    finding = _run([str(CHECKS), name], cwd=REPO_ROOT, env=_env(bindir, log))
    assert finding.returncode == 1, finding.stdout + finding.stderr
    uv.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    missing = _run([str(CHECKS), name], cwd=REPO_ROOT, env=_env(bindir, log))
    assert missing.returncode == 69, missing.stdout + missing.stderr


def test_workflows_runs_zizmor_after_an_actionlint_failure(tmp_path: Path) -> None:
    bindir, log = _recording_uv(tmp_path)
    (bindir / "uv").write_text(
        '#!/bin/sh\necho "$*" >> "$UV_CALL_LOG"\n'
        'case "$*" in *actionlint*version*) exit 0;; *actionlint*) exit 1;; esac\nexit 0\n',
        encoding="utf-8",
    )
    done = _run([str(CHECKS), "workflows"], cwd=REPO_ROOT, env=_env(bindir, log))
    assert done.returncode == 1
    assert any("zizmor" in call and "version" not in call for call in _calls(log))


def test_literals_checks_the_staged_diff(tmp_path: Path) -> None:
    (call,) = _direct(tmp_path, "literals")
    assert "tools/check_blocked_literals.py" in call and "--staged" in call


def test_policy_runs_the_remaining_checkers_after_one_fails(tmp_path: Path) -> None:
    bindir, log = _recording_uv(tmp_path)
    (bindir / "uv").write_text(
        '#!/bin/sh\necho "$*" >> "$UV_CALL_LOG"\ncase "$*" in *check_kst.py*) exit 1;; esac\nexit 0\n',
        encoding="utf-8",
    )
    done = _run([str(CHECKS), "policy"], cwd=REPO_ROOT, env=_env(bindir, log))
    assert done.returncode == 1
    ran = [call for call in _calls(log) if "--version" not in call]
    assert [c for c in POLICY_CHECKERS if any(f"tools/{c}.py" in call for call in ran)] == list(POLICY_CHECKERS)


def test_the_test_subcommand_defaults_to_the_ci_scope_and_accepts_a_narrower_one(tmp_path: Path) -> None:
    (default,) = _direct(tmp_path, "test")
    (narrow,) = _direct(tmp_path, "test", "tests/unit")
    for scope in ("tests/unit", "tests/engine", "tests/integration", "tests/shadow"):
        assert scope in default
    assert "tests/engine" not in narrow and "tests/unit" in narrow


def _test_argv(tmp_path: Path, workers: str | None, *args: str) -> list[str]:
    """The argv checks.sh hands to uv, one element per argument."""
    bindir, log = _recording_uv(tmp_path)
    (bindir / "uv").write_text(UV_ARGV_LOGGER, encoding="utf-8")
    env = _env(bindir, log)
    env.pop("SCA_PYTEST_WORKERS", None)
    if workers is not None:
        env["SCA_PYTEST_WORKERS"] = workers
    done = _run([str(CHECKS), "test", *args], cwd=REPO_ROOT, env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    return _calls(log)


def _flag_at(argv: list[str], value: str) -> int:
    pairs = [i for i in range(len(argv) - 1) if argv[i] == "-n" and argv[i + 1] == value]
    assert pairs, argv
    return pairs[0]


def test_the_worker_count_from_env_goes_before_the_callers_arguments(tmp_path: Path) -> None:
    argv = _test_argv(tmp_path, "auto")
    assert "--cov=slack_cli_agent" in _test_argv_with(tmp_path, {"SCA_PYTEST_COVERAGE": "1"})
    assert _flag_at(argv, "auto") < argv.index("tests/unit")
    explicit = _test_argv(tmp_path, "auto", "tests/unit", "-n", "0")
    assert _flag_at(explicit, "auto") < _flag_at(explicit, "0")


def test_an_unset_or_empty_worker_count_adds_no_flag(tmp_path: Path) -> None:
    for workers in (None, ""):
        assert "-n" not in _test_argv(tmp_path, workers), workers


def test_ci_sets_the_worker_count_in_the_unit_job_env() -> None:
    job_env = re.search(r"^    env:\n((?:      .*\n)+)", _job_block("unit"), re.MULTILINE)
    assert job_env, _job_block("unit")
    assert re.search(r"^      SCA_PYTEST_WORKERS: auto$", job_env.group(1), re.MULTILINE)
    assert "SCA_PYTEST_WORKERS" not in _job_block("lint")


def _test_argv_with(tmp_path: Path, env_extra: dict[str, str], *args: str) -> list[str]:
    bindir, log = _recording_uv(tmp_path)
    (bindir / "uv").write_text(UV_ARGV_LOGGER, encoding="utf-8")
    env = _env(bindir, log)
    env.update(env_extra)
    done = _run([str(CHECKS), "test", *args], cwd=REPO_ROOT, env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    return _calls(log)


def test_coverage_off_keeps_the_default_scope_and_drops_only_the_cov_flags(tmp_path: Path) -> None:
    on = _test_argv_with(tmp_path, {"SCA_PYTEST_COVERAGE": "1"})
    off = _test_argv_with(tmp_path, {"SCA_PYTEST_COVERAGE": "0"})
    assert any(arg.startswith("--cov") for arg in on)
    assert not any(arg.startswith("--cov") for arg in off)
    assert [a for a in on if not a.startswith("--cov")] == off


def _fake_env_python(tmp_path: Path, version: str) -> str:
    """A project environment directory whose python reports the given major.minor."""
    env_dir = Path(tempfile.mkdtemp(dir=tmp_path)) / "venv"
    (env_dir / "bin").mkdir(parents=True)
    python = env_dir / "bin" / "python"
    python.write_text(f"#!/bin/sh\necho {version}\n", encoding="utf-8")
    python.chmod(0o755)
    return str(env_dir)


def test_coverage_defaults_off_on_the_python_311_environment_and_on_elsewhere(tmp_path: Path) -> None:
    # A local run on 3.11 with coverage kills threads at start (gh-98257), so its
    # default must match what CI does for that version.
    def has_cov(env_extra: dict[str, str]) -> bool:
        return any(arg.startswith("--cov") for arg in _test_argv_with(tmp_path, env_extra))

    assert not has_cov({"UV_PROJECT_ENVIRONMENT": _fake_env_python(tmp_path, "3.11")})
    assert has_cov({"UV_PROJECT_ENVIRONMENT": _fake_env_python(tmp_path, "3.14")})
    assert has_cov({"UV_PROJECT_ENVIRONMENT": str(tmp_path / "no-such-env")})
    assert has_cov({"UV_PROJECT_ENVIRONMENT": _fake_env_python(tmp_path, "3.11"), "SCA_PYTEST_COVERAGE": "1"})


def test_ci_turns_coverage_off_only_for_python_311() -> None:
    unit = _job_block("unit")
    job_env = re.search(r"^    env:\n((?:      .*\n)+)", unit, re.MULTILINE)
    assert job_env, unit
    expected = "      SCA_PYTEST_COVERAGE: ${{ matrix.python-version == '3.11' && '0' || '1' }}"
    assert expected in job_env.group(1).splitlines(), job_env.group(1)


def test_an_unknown_subcommand_fails(tmp_path: Path) -> None:
    bindir, log = _recording_uv(tmp_path)
    done = _run([str(CHECKS), "nope"], cwd=REPO_ROOT, env=_env(bindir, log))
    assert done.returncode != 0
    assert _calls(log) == []


def _hook_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".beads" / "hooks").mkdir(parents=True)
    (repo / "tools").mkdir()
    subprocess.run(["git", "init", "-q", "-b", "feat/x"], cwd=repo, check=True, timeout=60)
    (repo / "a.py").write_text("X = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.py"], cwd=repo, check=True, timeout=60)
    shutil.copy2(CHECKS, repo / "tools" / "checks.sh")
    shutil.copy2(PRE_COMMIT, repo / ".beads" / "hooks" / "pre-commit")
    # The hook checks an export of the index, so the entry point has to be staged.
    subprocess.run(["git", "add", "tools/checks.sh"], cwd=repo, check=True, timeout=60)
    return repo


def test_the_pre_commit_hook_issues_what_checks_sh_issues_for_every_gate(tmp_path: Path) -> None:
    repo = _hook_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    done = _run([str(repo / ".beads" / "hooks" / "pre-commit")], cwd=repo, env=_env(bindir, log))
    assert done.returncode == 0, done.stdout + done.stderr
    expected = [
        call
        for name in ("type", "comments", "lint", "identifiers", "policy", "literals")
        for call in _direct(tmp_path, name)
    ]
    assert sorted(_calls(log)) == sorted(expected)


def test_the_pre_commit_hook_skips_only_the_type_gate_when_no_python_is_staged(tmp_path: Path) -> None:
    repo = _hook_repo(tmp_path)
    subprocess.run(["git", "rm", "-q", "--cached", "a.py"], cwd=repo, check=True, timeout=60)
    bindir, log = _recording_uv(tmp_path)
    done = _run([str(repo / ".beads" / "hooks" / "pre-commit")], cwd=repo, env=_env(bindir, log))
    assert done.returncode == 0, done.stdout + done.stderr
    expected = [
        call for name in ("comments", "lint", "identifiers", "policy", "literals") for call in _direct(tmp_path, name)
    ]
    assert sorted(_calls(log)) == sorted(expected)


def test_the_pre_commit_hook_refuses_a_commit_on_main_before_any_check(tmp_path: Path) -> None:
    repo = _hook_repo(tmp_path)
    subprocess.run(["git", "checkout", "-q", "-b", "main"], cwd=repo, check=True, timeout=60)
    bindir, log = _recording_uv(tmp_path)
    done = _run([str(repo / ".beads" / "hooks" / "pre-commit")], cwd=repo, env=_env(bindir, log))
    assert done.returncode != 0
    assert f"git worktree add --no-track {repo.parent.resolve()}/" in done.stderr
    assert _calls(log) == []


def test_the_pre_commit_hook_lets_a_detached_head_through(tmp_path: Path) -> None:
    repo = _hook_repo(tmp_path)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "commit", "-q", "-m", "x"], cwd=repo, check=True, timeout=60)
    subprocess.run(["git", "checkout", "-q", "-b", "main"], cwd=repo, check=True, timeout=60)
    subprocess.run(["git", "checkout", "-q", "--detach"], cwd=repo, check=True, timeout=60)
    bindir, log = _recording_uv(tmp_path)
    done = _run([str(repo / ".beads" / "hooks" / "pre-commit")], cwd=repo, env=_env(bindir, log))
    assert done.returncode == 0, done.stdout + done.stderr


def test_ci_reaches_lint_type_and_test_only_through_checks_sh(tmp_path: Path) -> None:
    commands = _checks_commands()
    names = {command.split()[1] for command in commands}
    assert {"lint", "type", "comments", "identifiers", "policy", "workflows", "shell", "test"} <= names, commands
    bindir, log = _recording_uv(tmp_path)
    for command in commands:
        done = _run(["bash", "-c", command], cwd=REPO_ROOT, env=_env(bindir, log))
        assert done.returncode == 0, done.stdout + done.stderr
    expected = [call for command in commands for call in _direct(tmp_path, *command.split()[1:])]
    assert sorted(_calls(log)) == sorted(expected)


def test_ci_has_no_check_command_of_its_own() -> None:
    """A direct ruff, mypy or pytest line is a second definition that can drift."""
    own = [
        command
        for command in _workflow_commands()
        if not command.startswith("tools/checks.sh ") and any(tool in command for tool in TOOL_NAMES)
    ]
    assert own == []


def test_the_ci_scan_notices_a_direct_ruff_line() -> None:
    drifted = "      - name: lint\n        run: uv run --no-sync ruff check src\n"
    found = [m.group(1) for m in re.finditer(r"^\s+run: (.+)$", drifted, re.MULTILINE)]
    assert any("ruff" in command for command in found)


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_the_push_gate_runs_the_unit_suite_through_checks_sh(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "tools").mkdir(parents=True)
    (repo / ".venv" / "bin").mkdir(parents=True)
    python = repo / ".venv" / "bin" / "python"
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.chmod(0o755)
    shutil.copy2(CHECKS, repo / "tools" / "checks.sh")
    shutil.copy2(PREPUSH, repo / "tools" / "prepush-tests.sh")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], cwd=repo, check=True, timeout=60)
    subprocess.run([*git, "add", "tools"], cwd=repo, check=True, timeout=60)
    subprocess.run([*git, "commit", "-q", "-m", "x"], cwd=repo, check=True, timeout=60)
    bindir, log = _recording_uv(tmp_path)
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Python 3.14 이 없어" in done.stderr
    assert sorted(_calls(log)) == sorted(
        ["python find 3.14", *_direct(tmp_path, "test", "tests/unit"), *_static_gates(tmp_path)]
    )


def _gate_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "tools").mkdir(parents=True)
    (repo / ".venv" / "bin").mkdir(parents=True)
    python = repo / ".venv" / "bin" / "python"
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.chmod(0o755)
    shutil.copy2(CHECKS, repo / "tools" / "checks.sh")
    shutil.copy2(PREPUSH, repo / "tools" / "prepush-tests.sh")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], cwd=repo, check=True, timeout=60)
    subprocess.run([*git, "add", "tools"], cwd=repo, check=True, timeout=60)
    subprocess.run([*git, "commit", "-q", "-m", "x"], cwd=repo, check=True, timeout=60)
    return repo


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_the_push_gate_runs_the_newest_ci_interpreter_in_its_own_venv_when_installed(tmp_path: Path) -> None:
    repo = _gate_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    env["UV_PYTHON_FIND_STATUS"] = "0"
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    cpus = int(subprocess.run(["getconf", "_NPROCESSORS_ONLN"], capture_output=True, text=True, check=True).stdout)
    workers = str(max(cpus // 2, 2))
    test_call = _direct(tmp_path, "test", "-n", workers, "tests/unit")
    assert sorted(_calls(log)) == sorted(
        [
            "python find 3.14",
            "sync --locked --extra dev --python 3.14 -q",
            *test_call,
            *test_call,
            *_static_gates(tmp_path),
        ]
    )
    envs = Path(f"{log}.env").read_text(encoding="utf-8").splitlines()
    assert f"run|{repo}/.venv" in envs
    assert f"run|{repo}/.venv-3.14" in envs
    assert f"sync|{repo}/.venv-3.14" in envs


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.parametrize("tool", ["ruff", "mypy", "check_comments", "check_identifiers"])
def test_a_static_check_failure_on_the_export_blocks_the_push(tmp_path: Path, tool: str) -> None:
    repo = _gate_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    uv = bindir / "uv"
    uv.write_text(
        uv.read_text(encoding="utf-8").replace(
            "exit 0\n", f'case "$*" in *"{tool}"*) case "$*" in *--version*) exit 0;; esac; exit 1;; esac\nexit 0\n'
        ),
        encoding="utf-8",
    )
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode == 1, done.stdout + done.stderr


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_a_failure_on_the_newest_interpreter_blocks_the_push(tmp_path: Path) -> None:
    repo = _gate_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    uv = bindir / "uv"
    uv.write_text(
        uv.read_text(encoding="utf-8").replace(
            "exit 0\n", '[ "$UV_PROJECT_ENVIRONMENT" = "$REPO_314" ] && [ "$1" = run ] && exit 1\nexit 0\n'
        ),
        encoding="utf-8",
    )
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    env["UV_PYTHON_FIND_STATUS"] = "0"
    env["REPO_314"] = f"{repo}/.venv-3.14"
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode != 0
    assert "Python 3.14 시험이 실패했다" in done.stderr


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_a_failure_on_the_floor_interpreter_blocks_the_push_even_when_the_newest_passes(tmp_path: Path) -> None:
    repo = _gate_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    uv = bindir / "uv"
    uv.write_text(
        uv.read_text(encoding="utf-8").replace(
            "exit 0\n", '[ "$UV_PROJECT_ENVIRONMENT" = "$REPO_FLOOR" ] && [ "$1" = run ] && exit 1\nexit 0\n'
        ),
        encoding="utf-8",
    )
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    env["UV_PYTHON_FIND_STATUS"] = "0"
    env["REPO_FLOOR"] = f"{repo}/.venv"
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode != 0


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_a_venv_that_cannot_be_built_for_the_newest_interpreter_warns_and_keeps_the_floor_result(
    tmp_path: Path,
) -> None:
    repo = _gate_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    uv = bindir / "uv"
    uv.write_text(
        uv.read_text(encoding="utf-8").replace("exit 0\n", '[ "$1" = sync ] && exit 1\nexit 0\n'),
        encoding="utf-8",
    )
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    env["UV_PYTHON_FIND_STATUS"] = "0"
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "가상환경을 만들지 못해" in done.stderr


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_a_tree_that_already_passed_is_not_tested_again(tmp_path: Path) -> None:
    repo = _gate_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    first = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert first.returncode == 0, first.stdout + first.stderr
    ran_first = _calls(log)
    second = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert [call for call in _calls(log) if not call.startswith("python find")] == [
        call for call in ran_first if not call.startswith("python find")
    ]
    assert "이미 통과" in second.stderr


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_a_tree_that_passed_without_the_newest_interpreter_is_tested_again_once_it_is_installed(
    tmp_path: Path,
) -> None:
    repo = _gate_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    first = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert first.returncode == 0, first.stdout + first.stderr
    ran_first = len(_calls(log))
    env["UV_PYTHON_FIND_STATUS"] = "0"
    second = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert len(_calls(log)) > ran_first
    assert "이미 통과" not in second.stderr
    ran_second = len(_calls(log))
    third = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert third.returncode == 0, third.stdout + third.stderr
    assert len(_calls(log)) == ran_second + 1
    assert "이미 통과" in third.stderr


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_a_tree_that_passed_on_both_interpreters_is_not_tested_again_without_the_newest(tmp_path: Path) -> None:
    repo = _gate_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    env["UV_PYTHON_FIND_STATUS"] = "0"
    first = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert first.returncode == 0, first.stdout + first.stderr
    ran_first = len(_calls(log))
    env["UV_PYTHON_FIND_STATUS"] = "1"
    second = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "이미 통과" in second.stderr
    assert len(_calls(log)) == ran_first + 1


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_a_failed_tree_is_tested_again_on_the_next_push(tmp_path: Path) -> None:
    repo = _gate_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    uv = bindir / "uv"
    uv.write_text(
        uv.read_text(encoding="utf-8").replace("exit 0\n", '[ "$1" = run ] && exit 1\nexit 0\n'),
        encoding="utf-8",
    )
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    first = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert first.returncode != 0
    ran_first = len(_calls(log))
    second = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert second.returncode != 0
    assert len(_calls(log)) > ran_first


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_a_suite_that_runs_past_the_limit_is_killed_and_blocks_the_push(tmp_path: Path) -> None:
    repo = _gate_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    pid_file = tmp_path / "child-pid"
    uv = bindir / "uv"
    uv.write_text(
        uv.read_text(encoding="utf-8").replace(
            "exit 0\n", f'case "$*" in *tests/unit*) sleep 300 & echo $! > {pid_file}; wait;; esac\nexit 0\n'
        ),
        encoding="utf-8",
    )
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    env["PREPUSH_TIMEOUT_SEC"] = "2"
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode != 0
    assert "시간 제한" in done.stderr
    pid = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0)
    pytest.fail("the suite's child process outlived the limit")


def _job_block(name: str) -> str:
    text = WORKFLOW.read_text(encoding="utf-8")
    match = re.search(rf"^  {name}:\n(.*?)(?=^  \w[\w-]*:\n|\Z)", text, re.MULTILINE | re.DOTALL)
    assert match, name
    return match.group(1)


def test_lint_and_unit_run_on_linux() -> None:
    assert re.search(r"runs-on: ubuntu-latest", _job_block("lint"))
    assert re.search(r"runs-on: ubuntu-latest", _job_block("unit"))


def test_no_job_waits_on_another_because_a_skipped_job_satisfies_a_required_check() -> None:
    assert not re.search(r"^\s+needs:", WORKFLOW.read_text(encoding="utf-8"), re.MULTILINE)


def test_only_pull_request_runs_are_cancelled_and_main_pushes_get_their_own_group() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in text
    group = re.search(r"^  group: (.+)$", text, re.MULTILINE)
    assert group and "github.sha" in group.group(1)


def _uv_failing(tmp_path: Path, tool: str, *, run_status: int, version_status: int) -> tuple[Path, Path]:
    """A uv that matches argv one argument at a time, so a probe passed as one word does not match.

    Its run of tool ends with run_status and its tool --version with version_status.
    """
    bindir, log = _recording_uv(tmp_path)
    bars = tool.replace(" ", "|")
    (bindir / "uv").write_text(
        "#!/bin/sh\n"
        'echo "$*" >> "$UV_CALL_LOG"\n'
        'argv=$(printf "%s|" "$@")\n'
        'case "$argv" in\n'
        f'  "run|--no-sync|{bars}|--version|") echo probe-output; exit {version_status} ;;\n'
        f'  "run|--no-sync|{bars}|"*) exit {run_status} ;;\n'
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    return bindir, log


@pytest.mark.parametrize(
    ("subcommand", "tool"),
    [
        ("lint", "ruff"),
        ("type", "python"),
        ("comments", "python"),
        ("identifiers", "python"),
        ("policy", "python"),
        ("literals", "python"),
        ("test", "python -m pytest"),
    ],
)
def test_a_missing_tool_is_reported_as_missing_not_as_a_violation(tmp_path: Path, subcommand: str, tool: str) -> None:
    bindir, log = _uv_failing(tmp_path, tool, run_status=2, version_status=2)
    done = _run([str(CHECKS), subcommand], cwd=REPO_ROOT, env=_env(bindir, log))
    assert done.returncode == 69, done.stderr
    assert "uv sync --extra dev" in done.stderr
    assert "probe-output" not in done.stdout + done.stderr
    assert f"run --no-sync {tool} --version" in _calls(log)


@pytest.mark.parametrize("status", [1, 2, 3])
def test_a_failure_with_the_tool_present_keeps_the_tools_exit_code(tmp_path: Path, status: int) -> None:
    bindir, log = _uv_failing(tmp_path, "python -m pytest", run_status=status, version_status=0)
    done = _run([str(CHECKS), "test"], cwd=REPO_ROOT, env=_env(bindir, log))
    assert done.returncode == status
    assert "uv sync" not in done.stderr


def test_a_missing_uv_is_named_as_uv(tmp_path: Path) -> None:
    bindir, log = _recording_uv(tmp_path)
    (bindir / "uv").unlink()
    done = _run([str(CHECKS), "lint"], cwd=REPO_ROOT, env=_env(bindir, log))
    assert done.returncode == 69
    assert "uv 를 PATH 에서 찾지 못했다" in done.stderr


def test_the_pre_commit_hook_points_at_uv_sync_when_the_tool_is_missing(tmp_path: Path) -> None:
    repo = _hook_repo(tmp_path)
    bindir, log = _uv_failing(tmp_path, "ruff", run_status=2, version_status=2)
    done = _run([str(repo / ".beads" / "hooks" / "pre-commit")], cwd=repo, env=_env(bindir, log))
    assert done.returncode != 0
    assert "uv sync --extra dev" in done.stderr
    assert "ruff 위반" not in done.stderr


def test_the_pre_commit_hook_still_reports_a_violation(tmp_path: Path) -> None:
    repo = _hook_repo(tmp_path)
    bindir, log = _uv_failing(tmp_path, "ruff", run_status=1, version_status=0)
    done = _run([str(repo / ".beads" / "hooks" / "pre-commit")], cwd=repo, env=_env(bindir, log))
    assert done.returncode != 0
    assert "ruff 위반" in done.stderr


def test_policy_reports_a_missing_ruff_as_missing_not_as_a_violation(tmp_path: Path) -> None:
    bindir, log = _recording_uv(tmp_path)
    (bindir / "uv").write_text(
        "#!/bin/sh\n"
        'echo "$*" >> "$UV_CALL_LOG"\n'
        'case "$*" in\n'
        '  "run --no-sync ruff --version") exit 2 ;;\n'
        "  *check_complexity.py*) exit 1 ;;\n"
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    done = _run([str(CHECKS), "policy"], cwd=REPO_ROOT, env=_env(bindir, log))
    assert done.returncode == 69, done.stderr
    assert "uv sync --extra dev" in done.stderr


def test_policy_keeps_the_exit_code_of_a_real_complexity_violation_when_ruff_is_present(tmp_path: Path) -> None:
    bindir, log = _recording_uv(tmp_path)
    (bindir / "uv").write_text(
        '#!/bin/sh\necho "$*" >> "$UV_CALL_LOG"\ncase "$*" in *check_complexity.py*) exit 1;; esac\nexit 0\n',
        encoding="utf-8",
    )
    done = _run([str(CHECKS), "policy"], cwd=REPO_ROOT, env=_env(bindir, log))
    assert done.returncode == 1
