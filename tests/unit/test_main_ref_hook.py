"""main only moves to commits that came through origin, whatever git command moves it.

pre-commit is not run for cherry-pick, revert or a non-ff merge, so the
reference-transaction hook guards the ref itself. The checkout that production
runs from has no upstream and is moved by autosync and deploy; those paths must
keep working, so each git command they use is run here with the hook armed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HOOK = REPO_ROOT / ".beads" / "hooks" / "reference-transaction"
SCRIPTS = [
    REPO_ROOT / "scripts" / "autosync.sh",
    REPO_ROOT / "scripts" / "deploy.sh",
    REPO_ROOT / "scripts" / "deploy-remote.sh",
]

pytestmark = [pytest.mark.skipif(shutil.which("git") is None, reason="git is required"), pytest.mark.slow]


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid")
    env.update(GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    return env


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(["git", *args], cwd=cwd, env=_env(), capture_output=True, text=True, timeout=60)
    if check:
        assert done.returncode == 0, f"git {' '.join(args)}: {done.stdout}{done.stderr}"
    return done


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _build_template(root: Path) -> str:
    """origin, a pusher clone and an ops clone with the hook armed and no upstream on main."""
    origin = root / "origin.git"
    _git(root, "init", "-q", "--bare", "-b", "main", str(origin))
    pusher = root / "pusher"
    _git(root, "clone", "-q", str(origin), str(pusher))
    first = _commit(pusher, "first")
    _git(pusher, "push", "-q", "origin", "main")
    ops = root / "ops"
    _git(root, "clone", "-q", str(origin), str(ops))
    _git(ops, "branch", "--unset-upstream", "main")
    hooks = root / "hooks"
    hooks.mkdir()
    shutil.copy2(HOOK, hooks / "reference-transaction")
    _git(ops, "config", "core.hooksPath", str(hooks))
    return first


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    root = tmp_path_factory.mktemp("hook-template")
    return root, _build_template(root)


class Setup:
    def __init__(self, root: Path, source: tuple[Path, str]) -> None:
        template_root, self.first = source
        shutil.copytree(template_root, root, symlinks=True, dirs_exist_ok=True)
        for repo in ("pusher", "ops"):
            config = root / repo / ".git" / "config"
            config.write_text(
                config.read_text(encoding="utf-8").replace(str(template_root), str(root)), encoding="utf-8"
            )
        self.pusher = root / "pusher"
        self.ops = root / "ops"

    def publish(self, name: str) -> str:
        sha = _commit(self.pusher, name)
        _git(self.pusher, "push", "-q", "origin", "main")
        _git(self.ops, "fetch", "-q", "origin")
        return sha

    def main(self) -> str:
        return _git(self.ops, "rev-parse", "main").stdout.strip()


@pytest.fixture
def setup(tmp_path: Path, template: tuple[Path, str]) -> Setup:
    return Setup(tmp_path, template)


def test_the_hook_is_executable() -> None:
    assert os.access(HOOK, os.X_OK)


def test_the_scripts_that_move_the_ops_checkout_run_git_with_hooks_off() -> None:
    for script in SCRIPTS:
        text = script.read_text(encoding="utf-8")
        assert "-c core.hooksPath=/dev/null" in text, script.name


@pytest.mark.parametrize(
    "command",
    [
        ("merge", "--ff-only", "--quiet", "{want}"),
        ("checkout", "--quiet", "-B", "main", "{want}"),
        ("reset", "--hard", "-q", "{want}"),
    ],
)
def test_the_commands_autosync_and_deploy_use_pass_with_the_hook_armed(setup: Setup, command: tuple[str, ...]) -> None:
    want = setup.publish("second")
    _git(setup.ops, *[part.format(want=want) for part in command])
    assert setup.main() == want
    _git(setup.ops, "branch", "--unset-upstream", "main", check=False)


def test_a_rollback_to_an_older_commit_passes(setup: Setup) -> None:
    want = setup.publish("second")
    _git(setup.ops, "merge", "--ff-only", "-q", want)
    _git(setup.ops, "checkout", "-q", "-B", "main", setup.first)
    assert setup.main() == setup.first


def test_a_branch_commit_is_not_judged(setup: Setup) -> None:
    _git(setup.ops, "checkout", "-q", "-b", "fix/x")
    sha = _commit(setup.ops, "work")
    assert _git(setup.ops, "rev-parse", "fix/x").stdout.strip() == sha
    assert setup.main() == setup.first


def _feature_commit(setup: Setup) -> str:
    _git(setup.ops, "checkout", "-q", "-b", "fix/x")
    sha = _commit(setup.ops, "work")
    _git(setup.ops, "checkout", "-q", "main")
    return sha


def test_cherry_pick_onto_main_is_refused(setup: Setup) -> None:
    sha = _feature_commit(setup)
    done = _git(setup.ops, "cherry-pick", sha, check=False)
    assert done.returncode != 0
    assert "main 은 PR 로 머지된 커밋으로만" in done.stderr
    assert setup.main() == setup.first


def test_revert_on_main_is_refused(setup: Setup) -> None:
    want = setup.publish("second")
    _git(setup.ops, "merge", "--ff-only", "-q", want)
    done = _git(setup.ops, "revert", "--no-edit", want, check=False)
    assert done.returncode != 0
    assert setup.main() == want


@pytest.mark.slow
def test_a_non_fast_forward_merge_into_main_is_refused(setup: Setup) -> None:
    _feature_commit(setup)
    _commit(setup.ops, "other") if False else None
    # Diverge main from the feature branch through origin, so the merge is not a fast-forward.
    want = setup.publish("second")
    _git(setup.ops, "merge", "--ff-only", "-q", want)
    done = _git(setup.ops, "merge", "--no-ff", "--no-edit", "fix/x", check=False)
    assert done.returncode != 0
    assert "main 은 PR 로 머지된 커밋으로만" in done.stderr
    assert setup.main() == want


@pytest.mark.slow
def test_a_fast_forward_merge_of_a_local_branch_is_refused(setup: Setup) -> None:
    _feature_commit(setup)
    done = _git(setup.ops, "merge", "--ff-only", "fix/x", check=False)
    assert done.returncode != 0
    assert setup.main() == setup.first


def test_moving_main_by_update_ref_to_a_local_commit_is_refused(setup: Setup) -> None:
    sha = _feature_commit(setup)
    done = _git(setup.ops, "update-ref", "refs/heads/main", sha, check=False)
    assert done.returncode != 0
    assert setup.main() == setup.first


def test_deleting_the_main_ref_is_not_judged(setup: Setup) -> None:
    _git(setup.ops, "checkout", "-q", "--detach")
    _git(setup.ops, "branch", "-D", "main")
