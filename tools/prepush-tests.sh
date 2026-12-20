#!/usr/bin/env bash
# Run the CI unit suite against a clean export of the commit being pushed.
#
# CI checks out only tracked files, so a test that reads a gitignored local
# file (profiles/*.json) or a golden hash left stale by a prompt edit passes
# on this machine and fails on the runner. Exporting HEAD with git archive
# drops untracked and ignored files, so the same failures show up here,
# before the push. A person can skip once with SKIP_PREPUSH_TESTS=1; a bot turn
# cannot, because commit_bypass_guard denies any command that assigns it.
#
# Tests marked slow are left to CI, which runs the whole suite; this run stays short
# enough to be a habit.
#
# The suite runs once, on the repository .venv, whose interpreter
# .python-version names. Interpreter-specific failures on the other CI version
# are caught by the CI matrix, so a push never starts a second suite.
#
# One more axis CI judges on that a local run never reaches: the tree merged
# with the base branch. A conflicting pull request gets no workflow run at all,
# so it reports no checks rather than a failure.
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
# Tests and policy read only the exported tree, so a tree that passed once
# passes again; the conflict check above depends on the base and always runs.
tree=$(git -C "$repo" rev-parse "$rev^{tree}")
passed_log="$(git -C "$repo" rev-parse --path-format=absolute --git-common-dir)/prepush-passed"
if grep -qxF "$tree" "$passed_log" 2>/dev/null; then
  echo >&2 "prepush-tests: 이 트리($tree)는 이미 통과했다. 시험을 건너뛴다"
  exit 0
fi

limit=${PREPUSH_TIMEOUT_SEC:-900}

# Each suite runs in its own process group so a hung run takes its xdist
# workers down with it instead of piling up across pushes.
run_limited() {
  local marker pid watchdog status=0
  marker=$(mktemp "${TMPDIR:-/tmp}/prepush-timeout.XXXXXX")
  rm -f "$marker"
  set -m
  "$@" &
  pid=$!
  (
    set +m
    sleep "$limit"
    : >"$marker"
    kill -TERM -- "-$pid" 2>/dev/null
    sleep 10
    kill -KILL -- "-$pid" 2>/dev/null
  ) &
  watchdog=$!
  set +m
  wait "$pid" || status=$?
  kill -TERM -- "-$watchdog" 2>/dev/null || true
  wait "$watchdog" 2>/dev/null || true
  if [ -e "$marker" ]; then
    rm -f "$marker"
    echo >&2 "prepush-tests: 시간 제한 ${limit}초를 넘겨 시험을 종료했다 (PREPUSH_TIMEOUT_SEC 로 조정)"
    return 124
  fi
  return "$status"
}

tmp=$(mktemp -d "${TMPDIR:-/tmp}/prepush-tests.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
git -C "$repo" archive "$rev" | tar -x -C "$tmp"

echo >&2 "prepush-tests: unit tests on clean export of $(git -C "$repo" rev-parse --short "$rev")"
# Git exports GIT_DIR and friends to hooks, and in a linked worktree they
# point at this repository. Tests that build scratch repositories with plain
# `git` would then commit into the wrong place and fail only under the hook.
# shellcheck disable=SC2046
unset $(git rev-parse --local-env-vars)

workers=${SCA_PYTEST_WORKERS:-}
# pytest's pythonpath = ["src", "."] puts the export's src ahead of the
# editable install, so the exported code is what gets tested.
test_status=0
(
  cd "$tmp"
  # The export has no venv of its own; point uv at the one that has the dependencies.
  UV_PROJECT_ENVIRONMENT="$repo/.venv" SCA_PYTEST_WORKERS="$workers" run_limited "$tmp/tools/checks.sh" test-fast tests/unit
) || test_status=$?

# The static checks the hook runs on the work tree, run here on the exported
# commit: a staged-but-unfixed or hook-bypassed commit fails them only here.
# policy is not repeated: its four checkers run as tests/unit wrappers above.
static_status=0
(
  cd "$tmp"
  failed=0
  for check in lint comments identifiers type; do
    UV_PROJECT_ENVIRONMENT="$repo/.venv" "$tmp/tools/checks.sh" "$check" || failed=$?
  done
  exit "$failed"
) || static_status=$?

[ "$test_status" -eq 0 ] || exit "$test_status"
[ "$static_status" -eq 0 ] || exit "$static_status"
echo "$tree" >>"$passed_log"
