"""Code paths that must work for a wheel install: no .git, no src/ layout."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import slack_cli_agent
from slack_cli_agent.build_stamp import STAMP_FILE
from slack_cli_agent.core import source_state

COMMIT = "0123456789abcdef0123456789abcdef01234567"
SOURCE_PACKAGE = Path(slack_cli_agent.__file__).resolve().parent


def _site_package(tmp_path: Path, *, stamp: str | None) -> Path:
    package = tmp_path / "venv" / "lib" / "site-packages" / "slack_cli_agent"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    if stamp is not None:
        (package / STAMP_FILE).write_text(stamp + "\n", encoding="utf-8")
    return package


def test_installed_commit_reads_the_build_stamp_without_git(tmp_path: Path) -> None:
    package = _site_package(tmp_path, stamp=COMMIT)
    assert source_state.installed_commit(package) == COMMIT


def test_unstamped_package_outside_a_checkout_claims_nothing(tmp_path: Path) -> None:
    package = _site_package(tmp_path, stamp=None)
    assert source_state.installed_commit(package) == ""


def test_stamp_wins_over_the_checkout_head(tmp_path: Path) -> None:
    package = tmp_path / "repo" / "src" / "slack_cli_agent"
    package.mkdir(parents=True)
    git_dir = tmp_path / "repo" / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("f" * 40 + "\n", encoding="utf-8")
    assert source_state.installed_commit(package) == "f" * 40
    (package / STAMP_FILE).write_text(COMMIT, encoding="utf-8")
    assert source_state.installed_commit(package) == COMMIT


def test_unstamped_package_inside_a_foreign_repo_is_not_mistaken_for_its_checkout(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("f" * 40 + "\n", encoding="utf-8")
    package = tmp_path / ".venv" / "lib" / "site-packages" / "slack_cli_agent"
    package.mkdir(parents=True)
    assert source_state.installed_commit(package) == ""


def test_code_root_is_the_package_for_a_wheel_and_the_checkout_for_a_source_install(tmp_path: Path) -> None:
    wheel = _site_package(tmp_path, stamp=COMMIT)
    assert source_state.code_root(wheel) == wheel
    assert source_state.code_root(SOURCE_PACKAGE) == SOURCE_PACKAGE.parents[1]


def test_boot_commit_of_a_stamped_install_is_the_stamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = _site_package(tmp_path, stamp=COMMIT)
    monkeypatch.setattr(source_state, "package_dir", lambda: package)
    monkeypatch.setattr(source_state, "_boot", {})
    assert source_state.record_boot_commit() == COMMIT
    assert source_state.changed_since_boot() is False
    source_state.forget_boot_commit()


@pytest.mark.slow
def test_a_copy_of_the_package_without_git_reports_its_stamp_and_code_root(tmp_path: Path) -> None:
    site = tmp_path / "site"
    shutil.copytree(SOURCE_PACKAGE, site / "slack_cli_agent", ignore=shutil.ignore_patterns("__pycache__"))
    (site / "slack_cli_agent" / STAMP_FILE).write_text(COMMIT, encoding="utf-8")
    script = (
        "from slack_cli_agent.core.wiring.review import CODE_ROOT\n"
        "from slack_cli_agent.core.source_state import installed_commit\n"
        "from slack_cli_agent.supervise_cli import _installed_head\n"
        "print(installed_commit()); print(CODE_ROOT); print(_installed_head())\n"
    )
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(site), "HOME": str(tmp_path)}
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env,
        cwd=tmp_path, timeout=60, check=False,
    )
    assert done.returncode == 0, done.stderr
    commit, code_root, head = done.stdout.splitlines()
    package = (site / "slack_cli_agent").resolve()
    assert commit == COMMIT
    assert Path(code_root).resolve() == package
    assert head == f"('{COMMIT}', False)"
