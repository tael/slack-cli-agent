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
import sys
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
    "check_guard_tally_map",
    "check_docs",
)
POLICY_CHECKERS = (
    "check_kst",
    "check_atomic_write",
    "check_complexity",
    "check_module_length",
    "check_test_waits",
    "check_args_and_imports",
    "check_broad_except",
    "check_import_cycles",
    "check_blocked_literals",
    "check_guard_tally_map",
    "check_docs",
)


# A value no other sleep in the gate uses, so the stand-in sleep can tell the watchdog's countdown apart.
_LIMIT_SEC = 7

# uv does not find every keg-only interpreter by itself, so a venv hint has to name the resolver.
_RESOLVER_OPTION = '--python "$(tools/venv-python.sh)"'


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
        if key not in ("SKIP_PREPUSH_TESTS", "SCA_PUSH_FULL") and not key.startswith("SCA_PYTEST_")
    }
    env["PATH"] = f"{bindir}:{SYSTEM_PATH}"
    env["UV_CALL_LOG"] = str(log)
    # A shallow CI checkout has no origin/main for the eval subcommand to read.
    env["EVAL_BASE"] = "HEAD"
    env.pop("UV_PROJECT_ENVIRONMENT", None)
    return env


def _calls(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _run(argv: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=60)


# printf, not echo: dash echo swallows an "-n" argument.
UV_ARGV_LOGGER = '#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done > "$UV_CALL_LOG"\n'


_DIRECT_CALLS: dict[tuple[str, ...], list[str]] = {}


def _direct(tmp_path: Path, name: str, *args: str) -> list[str]:
    """What checks.sh issues for a subcommand; the answer is fixed, so each one runs once per process."""
    key = (name, *args)
    if key not in _DIRECT_CALLS:
        bindir, log = _recording_uv(tmp_path)
        done = _run([str(CHECKS), name, *args], cwd=REPO_ROOT, env=_env(bindir, log))
        assert done.returncode == 0, done.stdout + done.stderr
        _DIRECT_CALLS[key] = _calls(log)
    return list(_DIRECT_CALLS[key])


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


@pytest.mark.slow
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


@pytest.mark.slow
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


@pytest.mark.slow
def test_the_test_subcommand_defaults_to_the_ci_scope_and_accepts_a_narrower_one(tmp_path: Path) -> None:
    (default,) = _direct(tmp_path, "test")
    (narrow,) = _direct(tmp_path, "test", "tests/unit")
    for scope in ("tests/unit", "tests/engine", "tests/integration", "tests/shadow"):
        assert scope in default
    assert "tests/engine" not in narrow and "tests/unit" in narrow


@pytest.mark.slow
def test_test_fast_skips_slow_tests_and_coverage_but_keeps_the_ci_scope(tmp_path: Path) -> None:
    (fast,) = _direct(tmp_path, "test-fast")
    (full,) = _direct(tmp_path, "test")
    assert "-m not slow and not real_cli" in fast and "not slow" not in full
    assert "--cov" not in fast
    for scope in ("tests/unit", "tests/engine", "tests/integration", "tests/shadow"):
        assert scope in fast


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


@pytest.mark.slow
def test_the_worker_count_from_env_goes_before_the_callers_arguments(tmp_path: Path) -> None:
    argv = _test_argv(tmp_path, "auto")
    assert "--cov=slack_cli_agent" in _test_argv_with(tmp_path, {"SCA_PYTEST_COVERAGE": "1"})
    assert _flag_at(argv, "auto") < argv.index("tests/unit")
    explicit = _test_argv(tmp_path, "auto", "tests/unit", "-n", "0")
    assert _flag_at(explicit, "auto") < _flag_at(explicit, "0")


@pytest.mark.slow
def test_an_unset_or_empty_worker_count_is_sized_to_the_machine(tmp_path: Path) -> None:
    for workers in (None, ""):
        argv = _test_argv(tmp_path, workers)
        assert argv[argv.index("-n") + 1].isdigit(), workers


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


@pytest.mark.slow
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


@pytest.mark.slow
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


def test_the_push_gate_names_the_interpreter_resolver_when_the_venv_is_missing(tmp_path: Path) -> None:
    repo = _hook_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    done = _run([str(PREPUSH)], cwd=repo, env=_env(bindir, log))
    assert done.returncode == 1, done.stderr
    assert _RESOLVER_OPTION in done.stderr


@pytest.mark.slow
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


@pytest.mark.slow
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


@pytest.mark.slow
def test_the_pre_commit_hook_refuses_a_commit_on_main_before_any_check(tmp_path: Path) -> None:
    repo = _hook_repo(tmp_path)
    subprocess.run(["git", "checkout", "-q", "-b", "main"], cwd=repo, check=True, timeout=60)
    bindir, log = _recording_uv(tmp_path)
    done = _run([str(repo / ".beads" / "hooks" / "pre-commit")], cwd=repo, env=_env(bindir, log))
    assert done.returncode != 0
    assert f"git worktree add --no-track {repo.parent.resolve()}/" in done.stderr
    assert _calls(log) == []


@pytest.mark.slow
def test_the_pre_commit_hook_lets_a_detached_head_through(tmp_path: Path) -> None:
    repo = _hook_repo(tmp_path)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "commit", "-q", "-m", "x"], cwd=repo, check=True, timeout=60)
    subprocess.run(["git", "checkout", "-q", "-b", "main"], cwd=repo, check=True, timeout=60)
    subprocess.run(["git", "checkout", "-q", "--detach"], cwd=repo, check=True, timeout=60)
    bindir, log = _recording_uv(tmp_path)
    done = _run([str(repo / ".beads" / "hooks" / "pre-commit")], cwd=repo, env=_env(bindir, log))
    assert done.returncode == 0, done.stdout + done.stderr


def _without_temp_dirs(calls: list[str]) -> list[str]:
    """eval runs its evaluator from a fresh temporary directory on every call."""
    return sorted(re.sub(r"\S+/(?=fixed_eval\.py)", "", call) for call in calls)


@pytest.mark.slow
def test_ci_reaches_lint_type_and_test_only_through_checks_sh(tmp_path: Path) -> None:
    commands = _checks_commands()
    names = {command.split()[1] for command in commands}
    assert {"lint", "type", "comments", "identifiers", "policy", "workflows", "shell", "test"} <= names, commands
    bindir, log = _recording_uv(tmp_path)
    for command in commands:
        done = _run(["bash", "-c", command], cwd=REPO_ROOT, env=_env(bindir, log))
        assert done.returncode == 0, done.stdout + done.stderr
    expected = [call for command in commands for call in _direct(tmp_path, *command.split()[1:])]
    assert _without_temp_dirs(_calls(log)) == _without_temp_dirs(expected)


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
@pytest.mark.slow
def test_the_push_gate_runs_the_unit_suite_through_checks_sh(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "tools").mkdir(parents=True)
    (repo / ".venv" / "bin").mkdir(parents=True)
    python = repo / ".venv" / "bin" / "python"
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.chmod(0o755)
    shutil.copy2(CHECKS, repo / "tools" / "checks.sh")
    shutil.copy2(PREPUSH, repo / "tools" / "prepush-tests.sh")
    for helper in ("prepush_select.py", "pick_tests.py", "prepush_checks.py", "pytest_workers.py"):
        shutil.copy2(REPO_ROOT / "tools" / helper, repo / "tools" / helper)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], cwd=repo, check=True, timeout=60)
    subprocess.run([*git, "add", "tools"], cwd=repo, check=True, timeout=60)
    subprocess.run([*git, "commit", "-q", "-m", "x"], cwd=repo, check=True, timeout=60)
    bindir, log = _recording_uv(tmp_path)
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    env["SCA_PUSH_FULL"] = "1"
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert sorted(_calls(log)) == sorted([*_direct(tmp_path, "test-fast", "tests/unit"), *_static_gates(tmp_path)])


def _gate_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "tools").mkdir(parents=True)
    (repo / ".venv" / "bin").mkdir(parents=True)
    python = repo / ".venv" / "bin" / "python"
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.chmod(0o755)
    shutil.copy2(CHECKS, repo / "tools" / "checks.sh")
    shutil.copy2(PREPUSH, repo / "tools" / "prepush-tests.sh")
    for helper in ("prepush_select.py", "pick_tests.py", "prepush_checks.py", "pytest_workers.py"):
        shutil.copy2(REPO_ROOT / "tools" / helper, repo / "tools" / helper)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], cwd=repo, check=True, timeout=60)
    subprocess.run([*git, "add", "tools"], cwd=repo, check=True, timeout=60)
    subprocess.run([*git, "commit", "-q", "-m", "x"], cwd=repo, check=True, timeout=60)
    return repo


def _git(repo: Path, *args: str) -> str:
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args]
    done = _run(argv, cwd=repo, env=dict(os.environ))
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def _commit_change(repo: Path, relative: str, text: str) -> None:
    target = repo / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(repo, "add", relative)
    _git(repo, "commit", "-q", "-m", "change")


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.slow
def test_the_default_push_gate_runs_static_checks_and_only_the_related_tests(tmp_path: Path) -> None:
    repo = _gate_repo(tmp_path)
    _commit_change(repo, "src/pkg/mod.py", "X = 1\n")
    _commit_change(repo, "tests/unit/test_mod.py", "from pkg import mod\n")
    _commit_change(repo, "tests/unit/test_other.py", "import json\n")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _commit_change(repo, "src/pkg/mod.py", "X = 2\n")
    python = repo / ".venv" / "bin" / "python"
    python.write_text('#!/bin/sh\nexec "$REAL_PYTHON" "$@"\n', encoding="utf-8")
    bindir, log = _recording_uv(tmp_path)
    env = _env(bindir, log)
    env["REAL_PYTHON"] = sys.executable
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    calls = _calls(log)
    test_calls = [call for call in calls if "pytest" in call]
    assert len(test_calls) == 1 and "tests/unit/test_mod.py" in test_calls[0], calls
    assert "test_other.py" not in test_calls[0] and "tests/unit " not in test_calls[0], calls
    assert not any(" type" in call or "mypy" in call or "check_mypy_tests" in call for call in calls), calls
    for gate in ("lint", "comments", "identifiers", "policy"):
        assert any(call in calls for call in _direct(tmp_path, gate)), gate


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.parametrize(("runs", "workers"), [(None, "3"), ("99", "0")])
@pytest.mark.slow
def test_the_default_push_gate_shares_its_workers_with_the_other_runs(
    tmp_path: Path, runs: str | None, workers: str
) -> None:
    repo = _gate_repo(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    for name in ("a", "b", "c"):
        _commit_change(repo, f"tests/unit/test_{name}.py", "import json\n")
    python = repo / ".venv" / "bin" / "python"
    python.write_text('#!/bin/sh\nexec "$REAL_PYTHON" "$@"\n', encoding="utf-8")
    bindir, log = _recording_uv(tmp_path)
    env = _env(bindir, log)
    env["REAL_PYTHON"] = sys.executable
    env.pop("SCA_PYTEST_WORKERS", None)
    env.pop("SCA_CONCURRENT_RUNS", None)
    if runs is not None:
        env["SCA_CONCURRENT_RUNS"] = runs
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    test_calls = [call for call in _calls(log) if "pytest" in call]
    assert len(test_calls) == 1 and f" -n {workers} " in test_calls[0], test_calls


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.parametrize(("pytest_status", "gate_status"), [(5, 0), (1, 1)])
@pytest.mark.slow
def test_the_default_push_gate_passes_a_selection_with_only_slow_tests(
    tmp_path: Path, pytest_status: int, gate_status: int
) -> None:
    repo = _gate_repo(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _commit_change(repo, "tests/unit/test_slow_only.py", "import json\n")
    python = repo / ".venv" / "bin" / "python"
    python.write_text('#!/bin/sh\nexec "$REAL_PYTHON" "$@"\n', encoding="utf-8")
    bindir, log = _recording_uv(tmp_path)
    uv = bindir / "uv"
    # pytest exits 5 when the marker filter deselects every collected test.
    uv.write_text(
        uv.read_text(encoding="utf-8").replace(
            "exit 0\n", f'case "$*" in *"pytest -q"*) exit {pytest_status};; esac\nexit 0\n'
        ),
        encoding="utf-8",
    )
    env = _env(bindir, log)
    env["REAL_PYTHON"] = sys.executable
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode == gate_status, done.stdout + done.stderr


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.slow
def test_the_default_push_gate_never_rewrites_the_branch(tmp_path: Path) -> None:
    repo = _gate_repo(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _commit_change(repo, "src/pkg/mod.py", "X = 1\n")
    before = _git(repo, "rev-parse", "HEAD")
    bindir, log = _recording_uv(tmp_path)
    env = _env(bindir, log)
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    after = _git(repo, "rev-parse", "HEAD")
    assert after == before


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.slow
def test_the_default_push_gate_without_a_base_ref_runs_the_whole_unit_suite(tmp_path: Path) -> None:
    repo = _gate_repo(tmp_path)
    python = repo / ".venv" / "bin" / "python"
    python.write_text('#!/bin/sh\nexec "$REAL_PYTHON" "$@"\n', encoding="utf-8")
    bindir, log = _recording_uv(tmp_path)
    env = _env(bindir, log)
    env["REAL_PYTHON"] = sys.executable
    env["PREPUSH_BASE_REF"] = "origin/absent"
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert sum("pytest" in call and "tests/unit" in call for call in _calls(log)) == 1


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.parametrize("find_status", ["0", "1"])
@pytest.mark.slow
def test_one_push_runs_the_unit_suite_once_on_the_repo_venv(tmp_path: Path, find_status: str) -> None:
    repo = _gate_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    env["SCA_PUSH_FULL"] = "1"
    env["UV_PYTHON_FIND_STATUS"] = find_status
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    calls = _calls(log)
    assert sum("tests/unit" in call for call in calls) == 1, calls
    assert not any(call.startswith(("sync", "python find")) for call in calls), calls
    envs = Path(f"{log}.env").read_text(encoding="utf-8").splitlines()
    assert {line.split("|", 1)[1] for line in envs} == {f"{repo}/.venv"}


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.parametrize("tool", ["ruff", "mypy", "check_comments", "check_identifiers"])
@pytest.mark.slow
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
    env["SCA_PUSH_FULL"] = "1"
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode == 1, done.stdout + done.stderr


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.slow
def test_a_failure_on_the_unit_suite_blocks_the_push(tmp_path: Path) -> None:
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
    env["SCA_PUSH_FULL"] = "1"
    env["REPO_FLOOR"] = f"{repo}/.venv"
    done = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert done.returncode != 0


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.slow
def test_a_tree_that_already_passed_is_not_tested_again(tmp_path: Path) -> None:
    repo = _gate_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    env["SCA_PUSH_FULL"] = "1"
    first = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert first.returncode == 0, first.stdout + first.stderr
    ran_first = _calls(log)
    second = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _calls(log) == ran_first
    assert "이미 통과" in second.stderr


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.slow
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
    env["SCA_PUSH_FULL"] = "1"
    first = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert first.returncode != 0
    ran_first = len(_calls(log))
    second = _run([str(repo / "tools" / "prepush-tests.sh")], cwd=repo, env=env)
    assert second.returncode != 0
    assert len(_calls(log)) > ran_first


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.slow
def test_a_suite_that_runs_past_the_limit_is_killed_and_blocks_the_push(tmp_path: Path) -> None:
    repo = _gate_repo(tmp_path)
    bindir, log = _recording_uv(tmp_path)
    pid_file = tmp_path / "child-pid"
    started = tmp_path / "suite-started"
    os.mkfifo(started)
    uv = bindir / "uv"
    uv.write_text(
        uv.read_text(encoding="utf-8").replace(
            "exit 0\n",
            f'case "$*" in *tests/unit*) sleep 300 & echo $! > {pid_file}; echo up > {started}; wait;; esac\nexit 0\n',
        ),
        encoding="utf-8",
    )
    # The watchdog's countdown is the only wait of this length. Holding it until the suite has
    # recorded its child makes the order "child recorded, then limit reached" independent of load.
    fake_sleep = bindir / "sleep"
    fake_sleep.write_text(
        f'#!/bin/sh\n[ "$1" = {_LIMIT_SEC} ] && {{ read -r _ < {started}; exit 0; }}\nexec /bin/sleep "$@"\n',
        encoding="utf-8",
    )
    fake_sleep.chmod(0o755)
    env = _env(bindir, log)
    env["PREPUSH_BASE_REF"] = "origin/absent"
    env["SCA_PUSH_FULL"] = "1"
    env["PREPUSH_TIMEOUT_SEC"] = str(_LIMIT_SEC)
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


def test_only_the_aggregate_and_macos_jobs_wait_on_others_since_a_skipped_job_passes_a_required_check() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    without_aggregate = text.replace(_job_block("all-green"), "").replace(_job_block("macos"), "")
    assert not re.search(r"^\s+needs:", without_aggregate, re.MULTILINE)
    assert re.search(r"^\s+needs:", _job_block("all-green"), re.MULTILINE)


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


@pytest.mark.slow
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
    assert _RESOLVER_OPTION in done.stderr
    assert "probe-output" not in done.stdout + done.stderr
    assert f"run --no-sync {tool} --version" in _calls(log)


@pytest.mark.slow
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


@pytest.mark.slow
def test_the_pre_commit_hook_points_at_uv_sync_when_the_tool_is_missing(tmp_path: Path) -> None:
    repo = _hook_repo(tmp_path)
    bindir, log = _uv_failing(tmp_path, "ruff", run_status=2, version_status=2)
    done = _run([str(repo / ".beads" / "hooks" / "pre-commit")], cwd=repo, env=_env(bindir, log))
    assert done.returncode != 0
    assert "uv sync --extra dev" in done.stderr
    assert "ruff 위반" not in done.stderr


@pytest.mark.slow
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
