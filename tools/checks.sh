#!/usr/bin/env bash
# The one definition of every check. The pre-commit hook, the push gate and CI
# call this script and nothing else, so a rule cannot be seen by one and not
# the other.
#
#   lint         ruff over src, tests and tools with the full rule set
#   type         mypy over src (no errors) and tests (per-file ratchet), evaluated for darwin (production)
#   comments     comment and docstring convention
#   identifiers  non-ASCII identifiers
#   policy       KST and atomic-write single source, complexity, module length, test wait,
#                argument count and function-level import ratchets, import cycles,
#                and the generic private-string scan of the tracked tree
#   literals     staged lines against the private-string list outside the repo
#   commit-msg   commit message file given as the argument, no attribution lines
#   suppressions noqa and type: ignore counts against the baseline
#   test         pytest; extra arguments replace the CI default scope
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
    echo >&2 "검사가 실패했고 '$probe --version' 도 실패했다. 이 트리의 가상환경에 개발 의존성이 없으면 uv sync --extra dev 를 먼저 실행한다"
    exit "$MISSING_TOOL"
  fi
  return "$status"
}

usage() {
  echo >&2 "usage: tools/checks.sh {lint|type|comments|identifiers|policy|literals|commit-msg|suppressions|test [pytest args...]}"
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
    for checker in check_kst check_atomic_write check_complexity check_module_length check_test_waits check_args_and_imports check_import_cycles check_blocked_literals; do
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
  test)
    if [ $# -eq 0 ]; then
      set -- tests/unit tests/engine tests/integration tests/shadow tests/test_handoff_claim.py
      # Python 3.11 lets a thread die at start when coverage installs its trace
      # hook while another install is in progress (CPython gh-98257), so a run
      # on that version goes without coverage. CI states the choice in the job
      # env; a local run reads the version from the project environment.
      coverage=${SCA_PYTEST_COVERAGE:-}
      if [ -z "$coverage" ]; then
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
    workers=()
    if [ -n "${SCA_PYTEST_WORKERS:-}" ]; then
      workers=(-n "$SCA_PYTEST_WORKERS")
    fi
    checked "python -m pytest" python -m pytest -q -p no:cacheprovider -o faulthandler_timeout=180 ${workers[@]+"${workers[@]}"} "$@"
    ;;
  *)
    usage
    ;;
esac
