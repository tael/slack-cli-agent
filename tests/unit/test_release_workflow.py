"""The release workflow publishes only a commit whose tests passed, and never writes to a branch.

The workflow is parsed with PyYAML through uvx so the project does not take the dependency.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RELEASE = REPO_ROOT / ".github" / "workflows" / "release.yml"
TESTS = REPO_ROOT / ".github" / "workflows" / "tests.yml"
BUILD = REPO_ROOT / "tools" / "build_release.sh"

PARSE = "import sys, json, yaml; print(json.dumps(yaml.safe_load(open(sys.argv[1]))))"


def _parse(path: Path) -> dict[str, Any]:
    if shutil.which("uvx") is None:
        pytest.skip("uvx 가 없다")
    done = subprocess.run(
        ["uvx", "--from", "pyyaml", "python", "-c", PARSE, str(path)],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120, check=False,
    )
    assert done.returncode == 0, done.stderr
    loaded: dict[str, Any] = json.loads(done.stdout)
    return loaded


@pytest.fixture(scope="module")
def release() -> dict[str, Any]:
    return _parse(RELEASE)


def _trigger(workflow: dict[str, Any]) -> dict[str, Any]:
    # YAML 1.1 reads a bare `on` as the boolean true, which JSON spells "true".
    return workflow.get("on") or workflow["true"]


@pytest.mark.slow
def test_it_starts_only_from_a_finished_run_of_the_tests_workflow_on_main(release: dict[str, Any]) -> None:
    trigger = _trigger(release)
    assert set(trigger) == {"workflow_run"}
    run = trigger["workflow_run"]
    assert run["workflows"] == [_parse(TESTS)["name"]]
    assert run["types"] == ["completed"]
    assert run["branches"] == ["main"]


def test_the_job_requires_a_passing_push_run_and_the_publish_switch(release: dict[str, Any]) -> None:
    condition = " ".join(release["jobs"]["publish"]["if"].split())
    assert "workflow_run.conclusion == 'success'" in condition
    assert "workflow_run.event == 'push'" in condition
    assert "vars.SCA_PUBLISH_RELEASE == 'true'" in condition


def test_write_permission_is_on_the_one_job_only(release: dict[str, Any]) -> None:
    assert release["permissions"] == {"contents": "read"}
    assert release["jobs"]["publish"]["permissions"] == {"contents": "write"}
    assert set(release["jobs"]) == {"publish"}


def test_it_checks_out_and_stamps_the_commit_that_passed(release: dict[str, Any]) -> None:
    job = release["jobs"]["publish"]
    sha = "${{ github.event.workflow_run.head_sha }}"
    assert job["env"]["SCA_BUILD_COMMIT"] == sha
    checkout = next(step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout"))
    assert checkout["with"]["ref"] == sha


def test_it_builds_through_the_script_and_never_pushes(release: dict[str, Any]) -> None:
    runs = "\n".join(step["run"] for step in release["jobs"]["publish"]["steps"] if "run" in step)
    assert "tools/build_release.sh" in runs
    assert "gh release create" in runs
    assert "git push" not in runs
    assert "uv build" not in runs


def test_the_release_is_tagged_with_the_commit_it_was_built_from(release: dict[str, Any]) -> None:
    runs = "\n".join(step["run"] for step in release["jobs"]["publish"]["steps"] if "run" in step)
    assert 'tag="build-${SCA_BUILD_COMMIT:0:12}"' in runs
    assert '--target "$SCA_BUILD_COMMIT"' in runs


@pytest.mark.slow
def test_build_script_stamps_the_given_commit_and_builds_a_wheel_only(tmp_path: Path) -> None:
    workdir = Path(tempfile.mkdtemp(dir=tmp_path))
    bindir = workdir / "bin"
    bindir.mkdir()
    log = workdir / "uv.log"
    (bindir / "uv").write_text(
        '#!/bin/sh\necho "$SCA_BUILD_COMMIT $*" >> "$UV_LOG"\nexit 1\n', encoding="utf-8"
    )
    (bindir / "uv").chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:/usr/bin:/bin", "UV_LOG": str(log), "SCA_BUILD_COMMIT": "d" * 40}

    scratch = workdir / "repo"
    (scratch / "tools").mkdir(parents=True)
    script = scratch / "tools" / BUILD.name
    shutil.copy(BUILD, script)
    done = subprocess.run([str(script)], env=env, capture_output=True, text=True, timeout=60, check=False)

    assert done.returncode != 0
    first = log.read_text(encoding="utf-8").splitlines()[0]
    assert first.startswith("d" * 40 + " build --wheel")
