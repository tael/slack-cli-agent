#!/usr/bin/env bash
# Run the CI unit suite against a clean export of the commit being pushed.
#
# CI checks out only tracked files, so a test that reads a gitignored local
# file (profiles/*.json) or a golden hash left stale by a prompt edit passes
# on this machine and fails on the runner. Exporting HEAD with git archive
# drops untracked and ignored files, so the same failures show up here,
# before the push. Skip once with SKIP_PREPUSH_TESTS=1.
#
# Two more axes CI judges on that a local run never reaches:
#   - the tree merged with the base branch. A conflicting pull request gets no
#     workflow run at all, so it reports no checks rather than a failure.
#   - the oldest supported interpreter. The local venv is one version; the
#     matrix is the floor and the newest, and a 3.12-only name passes here and
#     fails there.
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

base=${PREPUSH_BASE_REF:-origin/main}
# Best effort: offline, the check still runs against the last fetched base, which
# catches a conflict that was already there. Skipping on a failed fetch would turn
# the check off on exactly the push that needs it.
git -C "$repo" fetch -q origin "${base#origin/}" 2>/dev/null \
  || echo >&2 "prepush-tests: origin 조회에 실패했다. 마지막으로 받아 둔 $base 로 충돌을 본다"
if git -C "$repo" rev-parse --verify --quiet "$base" >/dev/null; then
  conflicts=$("$python" "$repo/tools/prepush_checks.py" --repo "$repo" --conflicts "$base") && status=0 || status=$?
  if [ "$status" -eq 3 ]; then
    echo >&2 "prepush-tests: $base 와 충돌한다. 충돌한 PR 은 CI run 이 생성되지 않아 체크가 0건으로 뜬다."
    printf '%s\n' "$conflicts" | sed 's/^/  /' >&2
    echo >&2 "prepush-tests: 'git merge $base' 로 해소한 뒤 다시 푸시한다."
    exit 1
  fi
  if [ "$status" -ne 0 ]; then
    echo >&2 "prepush-tests: 충돌 검사가 실패했다 (exit $status). 기준 ref 를 확인한다 : $base"
    exit 1
  fi
else
  echo >&2 "prepush-tests: $base 가 없어 충돌 검사를 건너뛴다"
fi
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

floor=$("$python" "$repo/tools/prepush_checks.py" --repo "$repo" --floor-python)
if ! command -v uv >/dev/null 2>&1; then
  echo >&2 "prepush-tests: uv 가 없어 하한 판 $floor 검사를 건너뛴다"
  exit 0
fi
echo >&2 "prepush-tests: unit tests on the oldest supported interpreter ($floor)"
uv run --python "$floor" --extra dev python -m pytest -q tests/unit -p no:cacheprovider
