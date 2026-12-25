#!/usr/bin/env python3
"""Decide whether the macos job of the tests workflow has to run for a main push.

    tools/macos_scope.py SHA

Writes run=true or run=false to $GITHUB_OUTPUT (stdout when unset). The job runs when a
file relevant to it changed since the last main commit whose macos job succeeded. When
that commit or the changed files cannot be found, it runs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence

WORKFLOW = "tests.yml"
JOB_NAME = "macos"
RUNS_LIMIT = 50

# Prefixes end with "/"; everything else is an exact path.
RELEVANT = (
    ".github/workflows/tests.yml",
    "tools/checks.sh",
    "tools/macos_scope.py",
    "tests/conftest.py",
    "pyproject.toml",
    "uv.lock",
    "tests/unit/test_register_launchd.py",
    "tests/unit/test_cli_init.py",
    "tests/unit/test_slack_credentials.py",
    "tests/unit/test_profile_lookup.py",
    "tests/unit/fake_exec.py",
    "tests/unit/preflight_support.py",
    "tools/register-launchd.sh",
    "tools/unblock.sh",
    "tools/templates/",
    "src/slack_cli_agent/cli.py",
    "src/slack_cli_agent/cli_base.py",
    "src/slack_cli_agent/profile_cli.py",
    "src/slack_cli_agent/config/paths.py",
    "src/slack_cli_agent/config/profile.py",
    "src/slack_cli_agent/slack/credentials.py",
    "src/slack_cli_agent/slack/keychain_backend.py",
    "src/slack_cli_agent/core/secrets.py",
    "src/slack_cli_agent/web/editor.py",
)


def is_relevant(path: str) -> bool:
    return any(path.startswith(item) if item.endswith("/") else path == item for item in RELEVANT)


def needs_macos(changed: Sequence[str] | None) -> bool:
    """None means the changed files are unknown."""
    return changed is None or any(is_relevant(path) for path in changed)


def _run(args: Sequence[str]) -> str:
    done = subprocess.run(args, capture_output=True, text=True, timeout=120, check=True)
    return done.stdout


def last_verified_sha(sha: str, api: Callable[[str], object]) -> str | None:
    """Newest earlier main commit whose macos job succeeded; skipped, cancelled and failed runs are passed over."""
    runs = api(f"actions/workflows/{WORKFLOW}/runs?branch=main&event=push&per_page={RUNS_LIMIT}")
    if not isinstance(runs, dict):
        return None
    for run in runs.get("workflow_runs", []):
        if run.get("head_sha") == sha:
            continue
        jobs = api(f"actions/runs/{run['id']}/jobs?per_page=100")
        if not isinstance(jobs, dict):
            continue
        for job in jobs.get("jobs", []):
            if job.get("name") == JOB_NAME and job.get("conclusion") == "success":
                return str(run["head_sha"])
    return None


def changed_since(base: str, sha: str, diff: Callable[[Sequence[str]], str]) -> list[str] | None:
    try:
        out = diff(["git", "diff", "--name-only", f"{base}..{sha}"])
    except (subprocess.SubprocessError, OSError):
        return None
    return [line for line in out.splitlines() if line]


def decide(
    sha: str, api: Callable[[str], object], diff: Callable[[Sequence[str]], str] = _run,
) -> bool:
    try:
        base = last_verified_sha(sha, api)
    except Exception:  # noqa: BLE001 - any lookup failure must fall back to running
        return True
    if base is None:
        return True
    return needs_macos(changed_since(base, sha, diff))


def _gh_api(path: str) -> object:
    repo = os.environ["GITHUB_REPOSITORY"]
    return json.loads(_run(["gh", "api", f"repos/{repo}/{path}"]))


def main(argv: Sequence[str]) -> int:
    if len(argv) != 1:
        print("사용법: macos_scope.py SHA", file=sys.stderr)
        return 2
    line = f"run={'true' if decide(argv[0], _gh_api) else 'false'}"
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
