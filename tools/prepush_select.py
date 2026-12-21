"""Pick the unit tests a push can have affected, from the files it changes.

The push gate runs these instead of the whole suite; CI runs everything. The
mapping is tools/pick_tests.py (test_<module>.py plus the files that import a
changed module), so it is a static scan: deterministic and well under a second.
A test that reaches the code only through a string or a data file is not found
here, and CI is where that surfaces.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from pick_tests import pick

#: Past this many files the mapping is too wide for a quick check (a change to a core
#: module), and only the test files that are part of the push itself run.
MAX_RELATED = 150
#: Exit code when the changed files cannot be computed; the caller must not read it as an empty selection.
SELECTION_FAILED = 2


def select(root: Path, changed: list[str]) -> list[str]:
    """Test files to run for `changed` paths, sorted."""
    picked, dropped = pick(changed, root=root, limit=MAX_RELATED)
    if dropped:
        return sorted(path for path in changed if path.startswith("tests/unit/test_") and (root / path).is_file())
    return sorted(picked)


def changed_files(repo: Path, base_ref: str) -> list[str]:
    """Paths HEAD adds on top of its merge base with `base_ref`."""
    base = subprocess.run(
        ["git", "merge-base", base_ref, "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()
    diff = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMR", base, "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return sorted(line for line in diff.stdout.splitlines() if line)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="tree to scan for tests")
    parser.add_argument("--git-dir", type=Path, help="repository whose history gives the changed files")
    parser.add_argument("--base", default="origin/main", help="ref the push is measured against")
    args = parser.parse_args(argv)
    try:
        changed = changed_files(args.git_dir or args.repo, args.base)
    except subprocess.CalledProcessError:
        print(f"prepush-select: {args.base} 기준 변경 파일을 구하지 못했다", file=sys.stderr)
        return SELECTION_FAILED
    for path in select(args.repo, changed):
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
