"""The two checks a local test run cannot reach: the merged tree and the oldest supported Python.

A conflict is worse than a failing test. GitHub cannot build `refs/pull/N/merge`
for a conflicting pull request, so no workflow run is created and the pull
request reports no checks at all, which reads like a settings problem.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

CONFLICT_EXIT = 3

REQUIRES_PYTHON = re.compile(r"^requires-python\s*=\s*[\"']([^\"']+)[\"']", re.MULTILINE)
LOWER_BOUND = re.compile(r">=\s*(\d+\.\d+)")


def floor_python(pyproject_text: str) -> str:
    """The oldest Python the package claims to support, as `major.minor`."""
    declaration = REQUIRES_PYTHON.search(pyproject_text)
    if declaration is None:
        raise ValueError("pyproject.toml 에 requires-python 이 없다")
    bound = LOWER_BOUND.search(declaration.group(1))
    if bound is None:
        raise ValueError(f"requires-python 에 하한이 없다: {declaration.group(1)}")
    return bound.group(1)


def conflicting_paths(repo: Path, base_ref: str) -> list[str]:
    """Paths that would conflict merging `base_ref` into HEAD, without touching the work tree."""
    done = subprocess.run(
        ["git", "merge-tree", "--write-tree", "--name-only", base_ref, "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if done.returncode == 0:
        return []
    # A ref it cannot resolve also exits 1, with nothing on stdout. Reading that as
    # a clean merge would turn the check off without saying so, which is the failure
    # this check exists to catch.
    if not done.stdout.strip():
        raise subprocess.CalledProcessError(done.returncode, done.args, done.stdout, done.stderr)
    lines = done.stdout.splitlines()
    names = []
    for line in lines[1:]:
        if not line:
            break
        names.append(line)
    return names


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--floor-python", action="store_true", help="print the oldest supported major.minor")
    parser.add_argument("--conflicts", metavar="BASE_REF", help="print paths that would conflict with BASE_REF")
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    if args.floor_python:
        print(floor_python((args.repo / "pyproject.toml").read_text(encoding="utf-8")))
        return 0
    if args.conflicts:
        names = conflicting_paths(args.repo, args.conflicts)
        for name in names:
            print(name)
        # 3, not 1: the caller has to tell conflicts apart from this script failing,
        # and an unresolvable ref already leaves with 1.
        return CONFLICT_EXIT if names else 0
    parser.error("--floor-python 이나 --conflicts 중 하나를 준다")
    return 2


if __name__ == "__main__":
    sys.exit(main())
