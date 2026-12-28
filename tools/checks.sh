#!/usr/bin/env bash
# The one definition of every check. The pre-commit hook, the push gate and CI
# call this script and nothing else, so a rule cannot be seen by one and not
# the other.
#
#   lint         ruff over src, tests and tools with the full rule set
#   type         mypy over src (no errors) and tests (per-file ratchet), evaluated for darwin (production)
#   comments     comment and docstring convention
#   hygiene      time.sleep and subprocess counts under tests/unit against the baseline
#   identifiers  non-ASCII identifiers
#   policy       KST and atomic-write single source, complexity, module length, test wait,
#                argument count and function-level import ratchets, import cycles,
#                the guard fire-tally map, document links and reachability,
#                and the generic private-string scan of the tracked tree
#   literals     staged lines against the private-string list outside the repo
#   commit-msg   commit message file given as the argument, no attribution lines
#   suppressions noqa and type: ignore counts against the baseline
#   workflows    actionlint and zizmor over .github/workflows
#   shell        shellcheck over the tracked shell scripts and git hooks
#   eval         the fixed tasks of the base commit (EVAL_BASE, default origin/main) over this tree's guards
#   test         pytest over everything but tests/real_cli; extra arguments replace the CI default scope
#   test-fast    the same without tests marked slow and without coverage, for the local and agent loop;
#                CI runs `test`, so every slow test still runs there
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

# Distinct from the tools' own codes: pytest uses 1-5 and ruff 1-2.
MISSING_TOOL=69

run() {
  uv run --no-sync "$@"
}

# A failing tool that cannot even print its version means the environment
# lacks it, which is not a violation in the checked code.
checked() {
  local probe=$1
  shift
  local status=0
  local -a probe_argv
  read -ra probe_argv <<<"$probe"
  run "$@" || status=$?
  if [ "$status" -ne 0 ] && ! run "${probe_argv[@]}" --version >/dev/null 2>&1; then
    echo >&2 "검사가 실패했고 '$probe --version' 도 실패했다. 이 트리의 가상환경에 개발 의존성이 없으면 uv sync --extra dev 를 먼저 실행한다. Python 판을 찾지 못하면 --python \"\$(tools/venv-python.sh)\" 를 붙인다"
    exit "$MISSING_TOOL"
  fi
  return "$status"
}

# Pinned, so the local run and CI judge the same text with the same rules.
ACTIONLINT_PKG=actionlint-py==1.7.12.25
ZIZMOR_PKG=zizmor==1.33.1
SHELLCHECK_PKG=shellcheck-py==0.12.0.1

# Runs a PyPI-packaged binary through uv. Like checked, a tool that cannot even
# print its version is a missing tool, not a violation.
#   packaged PACKAGE BINARY VERSION_FLAG [ARGS...]
packaged() {
  local package=$1 binary=$2 version_flag=$3
  shift 3
  local status=0
  uv tool run --from "$package" "$binary" "$@" || status=$?
  if [ "$status" -ne 0 ] && ! uv tool run --from "$package" "$binary" "$version_flag" >/dev/null 2>&1; then
    echo >&2 "검사가 실패했고 '$binary $version_flag' 도 실패했다. uv 가 $package 를 받지 못했으면 네트워크와 uv 설치를 확인한다"
    exit "$MISSING_TOOL"
  fi
  return "$status"
}

usage() {
  echo >&2 "usage: tools/checks.sh {lint|type|comments|hygiene|identifiers|policy|literals|commit-msg|suppressions|workflows|shell|eval|test|test-fast [pytest args...]}"
  exit 2
}

[ $# -ge 1 ] || usage
cmd=$1
shift

if ! command -v uv >/dev/null 2>&1; then
  echo >&2 "uv 를 PATH 에서 찾지 못했다. 검사를 돌리려면 uv 를 설치한다"
  exit "$MISSING_TOOL"
fi

case "$cmd" in
  lint)
    checked ruff ruff check src tests tools
    ;;
  type)
    checked python python tools/check_mypy_tests.py
    ;;
  comments)
    checked python python tools/check_comments.py
    ;;
  hygiene)
    checked python python tools/check_test_hygiene.py
    ;;
  identifiers)
    checked python python tools/check_identifiers.py
    ;;
  literals)
    checked python python tools/check_blocked_literals.py --staged
    ;;
  policy)
    # Every checker runs even when an earlier one fails, so one run lists all
    # violations. A missing tool still exits 69 at once.
    policy_status=0
    for checker in check_kst check_atomic_write check_complexity check_module_length check_test_waits check_args_and_imports check_broad_except check_import_cycles check_blocked_literals check_guard_tally_map check_docs; do
      # check_complexity shells out to ruff, so ruff is the tool whose absence it reports.
      probe=python
      [ "$checker" = check_complexity ] && probe=ruff
      checked "$probe" python "tools/$checker.py" || policy_status=$?
    done
    exit "$policy_status"
    ;;
  commit-msg)
    checked python python tools/check_commit_msg.py "$@"
    ;;
  suppressions)
    checked python python tools/check_suppressions.py
    ;;
  workflows)
    # Both run even when the first fails, so one run lists every finding.
    workflows_status=0
    packaged "$ACTIONLINT_PKG" actionlint -version || workflows_status=$?
    packaged "$ZIZMOR_PKG" zizmor --version --no-progress .github/workflows || workflows_status=$?
    exit "$workflows_status"
    ;;
  shell)
    # An exported tree (tools/prepush-tests.sh) has no .git, where git ls-files
    # prints nothing and shellcheck would pass over an empty list.
    shell_files=()
    if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
      shell_listing=$(git ls-files '*.sh' '.beads/hooks/*')
    else
      shell_listing=$(find . \( -name .venv -o -name node_modules \) -prune -o -type f \( -name '*.sh' -o -path './.beads/hooks/*' \) -print | sed 's|^\./||' | sort)
    fi
    while IFS= read -r shell_file; do
      [ -n "$shell_file" ] && shell_files+=("$shell_file")
    done <<<"$shell_listing"
    packaged "$SHELLCHECK_PKG" shellcheck --version ${shell_files[@]+"${shell_files[@]}"}
    ;;
  eval)
    # The evaluator and its tasks come from the base commit, outside this tree,
    # so the change under judgement cannot rewrite what judges it.
    base=${EVAL_BASE:-origin/main}
    if ! git rev-parse --verify --quiet "$base^{commit}" >/dev/null; then
      echo >&2 "고정 과제의 기준 커밋을 찾지 못했다 : $base. git fetch origin main 을 먼저 실행한다"
      exit "$MISSING_TOOL"
    fi
    fixed=$(mktemp -d)
    trap 'rm -rf "$fixed"' EXIT
    for name in fixed_eval.py fixed_tasks.jsonl; do
      if git cat-file -e "$base:tools/$name" 2>/dev/null; then
        git show "$base:tools/$name" >"$fixed/$name"
      else
        echo "기준 커밋에 tools/$name 이 없어 이 트리의 것을 쓴다"
        cp "tools/$name" "$fixed/$name"
      fi
    done
    checked python python "$fixed/fixed_eval.py" --src "$PWD/src"
    ;;
  test | test-fast)
    # The marker goes before the caller's arguments, so a -m among them wins.
    marker=()
    if [ "$cmd" = "test-fast" ]; then
      marker=(-m "not slow and not real_cli")
    fi
    if [ $# -eq 0 ]; then
      set -- tests/unit tests/engine tests/integration tests/shadow tests/test_handoff_claim.py
      # Python 3.11 lets a thread die at start when coverage installs its trace
      # hook while another install is in progress (CPython gh-98257), so a run
      # on that version goes without coverage. CI states the choice in the job
      # env; a local run reads the version from the project environment.
      coverage=${SCA_PYTEST_COVERAGE:-}
      if [ "$cmd" = "test-fast" ]; then
        coverage=0
      elif [ -z "$coverage" ]; then
        coverage=1
        env_python="${UV_PROJECT_ENVIRONMENT:-.venv}/bin/python"
        if [ -x "$env_python" ] &&
          [ "$("$env_python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" = "3.11" ]; then
          coverage=0
        fi
      fi
      if [ "$coverage" != "0" ]; then
        set -- "$@" --cov=slack_cli_agent --cov-report=term:skip-covered --cov-report=markdown:coverage.md
      fi
    fi
    # Overrides the -n of pyproject addopts while a -n among the caller's
    # arguments, which comes later, still wins.
    # Unset, the count follows the machine's cores and memory (container limit
    # included), so a small host is not handed the 12 workers of pyproject.
    workers_count=${SCA_PYTEST_WORKERS:-}
    if [ -z "$workers_count" ]; then
      workers_count=$(python3 tools/pytest_workers.py 2>/dev/null || true)
    fi
    workers=()
    if [ -n "$workers_count" ]; then
      workers=(-n "$workers_count")
    fi
    checked "python -m pytest" python -m pytest -q -p no:cacheprovider -o faulthandler_timeout=180 --durations=0 --durations-min=0.5 ${workers[@]+"${workers[@]}"} ${marker[@]+"${marker[@]}"} "$@"
    ;;
  *)
    usage
    ;;
esac
