#!/usr/bin/env bash
# The local push gate: static checks plus the unit tests the push can have affected,
# against a clean export of the commit being pushed. It is meant to finish in about
# ten seconds; the whole suite and the 1s time gate belong to CI. SCA_PUSH_FULL=1 runs
# the old gate, the whole unit suite, on demand.
#
# Nothing here rewrites history: the gate fetches the base ref and reads the merge with
# `git merge-tree`, and never rebases, merges or resets the branch being pushed. The main
# branch does not require a pull request to be up to date, and CI judges the merged tree.
#
# CI checks out only tracked files, so a test that reads a gitignored local
# file (profiles/*.json) or a golden hash left stale by a prompt edit passes
# on this machine and fails on the runner. Exporting HEAD with git archive
# drops untracked and ignored files, so the same failures show up here,
# before the push. A person can skip once with SKIP_PREPUSH_TESTS=1; a bot turn
# cannot, because commit_bypass_guard denies any command that assigns it.
#
# Tests marked slow are left to CI, which runs the whole suite; this run stays short
# enough to be a habit. In the default mode the unit tests are only the files changed in
# the push and the files importing a changed module (tools/prepush_select.py).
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
  echo >&2 "prepush-tests: $python missing; run 'uv sync --extra dev' first (add --python \"\$(tools/venv-python.sh)\" if Python is not found)"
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
full=${SCA_PUSH_FULL:-}
if [ "$full" = "1" ]; then
  passed_key=$tree
else
  # The selection depends on the merge base too, so the key carries it.
  merge_base=$(git -C "$repo" merge-base "$base" "$rev" 2>/dev/null || echo none)
  passed_key="fast $tree $merge_base"
fi
# A tree that passed the whole suite also passes the fast gate.
if grep -qxF "$tree" "$passed_log" 2>/dev/null || grep -qxF "$passed_key" "$passed_log" 2>/dev/null; then
  echo >&2 "prepush-tests: 이 트리($tree)는 이미 통과했다. 시험을 건너뛴다"
  exit 0
fi

if [ "$full" = "1" ]; then
  limit=${PREPUSH_TIMEOUT_SEC:-900}
else
  limit=${PREPUSH_TIMEOUT_SEC:-120}
fi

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

# shellcheck disable=SC2046
unset $(git rev-parse --local-env-vars)

if [ "$full" = "1" ]; then
  echo >&2 "prepush-tests: unit tests on clean export of $(git -C "$repo" rev-parse --short "$rev")"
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
  exit 0
fi

# Fast gate. The static checks run side by side with the selected tests; type is left to
# the pre-commit hook and CI because mypy alone would use most of the time budget.
# bash 3.2 on macOS has no mapfile.
selected=()
selection_status=0
selection=$("$python" "$tmp/tools/prepush_select.py" --repo "$tmp" --git-dir "$repo" --base "$base") || selection_status=$?
if [ "$selection_status" -ne 0 ]; then
  # No usable base means no way to tell what changed, and an empty selection would pass
  # without running a test; the whole unit suite is the safe reading.
  echo >&2 "prepush-tests: 변경 파일을 구하지 못해 unit 전체를 돌린다"
  selected=(tests/unit)
else
  while IFS= read -r selected_file; do
    [ -n "$selected_file" ] && selected+=("$selected_file")
  done <<<"$selection"
fi
echo >&2 "prepush-tests: fast gate on clean export of $(git -C "$repo" rev-parse --short "$rev"), ${#selected[@]} related unit test files (SCA_PUSH_FULL=1 for the whole suite)"

static_dir=$(mktemp -d "${TMPDIR:-/tmp}/prepush-static.XXXXXX")
trap 'rm -rf "$tmp" "$static_dir"' EXIT
static_checks=(lint comments identifiers policy)
static_pids=()
for check in "${static_checks[@]}"; do
  (cd "$tmp" && UV_PROJECT_ENVIRONMENT="$repo/.venv" "$tmp/tools/checks.sh" "$check") >"$static_dir/$check.log" 2>&1 &
  static_pids+=("$!")
done

test_status=0
if [ "${#selected[@]}" -gt 0 ]; then
  count=${#selected[@]}
  workers=${SCA_PYTEST_WORKERS:-}
  if [ -z "$workers" ]; then
    workers=$(( count < 3 ? count : 3 ))
    if [ -n "${SCA_CONCURRENT_RUNS:-}" ]; then
      share=$("$python" "$tmp/tools/pytest_workers.py")
      workers=$(( workers < share ? workers : share ))
    fi
  fi
  [ "$workers" -gt 1 ] || workers=0
  (
    cd "$tmp"
    # The 1s time gate is CI's: a gate that depends on how loaded this machine is would
    # fail a push for something the push did not change.
    UV_PROJECT_ENVIRONMENT="$repo/.venv" SCA_PYTEST_WORKERS="$workers" \
      SCA_TEST_TIME_FACTOR="${SCA_TEST_TIME_FACTOR:-5}" run_limited "$tmp/tools/checks.sh" test-fast "${selected[@]}"
  ) || test_status=$?
  # pytest exits 5 when it runs nothing: every selected test is marked slow, which CI runs.
  if [ "$test_status" -eq 5 ]; then
    echo >&2 "prepush-tests: 고른 시험이 전부 slow 라 실행한 것이 없다. CI 가 돌린다"
    test_status=0
  fi
fi

static_status=0
for i in "${!static_checks[@]}"; do
  check=${static_checks[$i]}
  check_status=0
  wait "${static_pids[$i]}" || check_status=$?
  if [ "$check_status" -ne 0 ]; then
    static_status=$check_status
    echo >&2 "prepush-tests: $check 검사가 실패했다. 'tools/checks.sh $check' 로 확인한다"
    cat "$static_dir/$check.log" >&2
  fi
done

[ "$test_status" -eq 0 ] || exit "$test_status"
[ "$static_status" -eq 0 ] || exit "$static_status"
echo "$passed_key" >>"$passed_log"
