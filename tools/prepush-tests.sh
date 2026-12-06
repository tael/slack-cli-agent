#!/usr/bin/env bash
# Run the CI unit suite against a clean export of the commit being pushed.
#
# CI checks out only tracked files, so a test that reads a gitignored local
# file (profiles/*.json) or a golden hash left stale by a prompt edit passes
# on this machine and fails on the runner. Exporting HEAD with git archive
# drops untracked and ignored files, so the same failures show up here,
# before the push. Skip once with SKIP_PREPUSH_TESTS=1.
set -euo pipefail

if [ "${SKIP_PREPUSH_TESTS:-}" = "1" ]; then
  echo >&2 "prepush-tests: skipped by SKIP_PREPUSH_TESTS=1"
  exit 0
fi

repo=$(git rev-parse --show-toplevel)
python="$repo/.venv/bin/python"
if [ ! -x "$python" ]; then
  echo >&2 "prepush-tests: $python missing; run 'uv sync --extra dev' first"
  exit 1
fi

rev=${1:-HEAD}
tmp=$(mktemp -d "${TMPDIR:-/tmp}/prepush-tests.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
git -C "$repo" archive "$rev" | tar -x -C "$tmp"

echo >&2 "prepush-tests: unit tests on clean export of $(git -C "$repo" rev-parse --short "$rev")"
# pytest's pythonpath = ["src", "."] puts the export's src ahead of the
# editable install, so the exported code is what gets tested.
# Git exports GIT_DIR and friends to hooks, and in a linked worktree they
# point at this repository. Tests that build scratch repositories with plain
# `git` would then commit into the wrong place and fail only under the hook.
# shellcheck disable=SC2046
unset $(git rev-parse --local-env-vars)
cd "$tmp"
"$python" -m pytest -q tests/unit -p no:cacheprovider
