#!/usr/bin/env bash
# The one definition of every check. The pre-commit hook, the push gate and CI
# call this script and nothing else, so a rule cannot be seen by one and not
# the other.
#
#   lint         ruff over src, tests and tools with the full rule set
#   type         mypy over src, evaluated for darwin (production)
#   comments     comment and docstring convention
#   identifiers  non-ASCII identifiers
#   test         pytest; extra arguments replace the CI default scope
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

run() {
  uv run --no-sync "$@"
}

usage() {
  echo >&2 "usage: tools/checks.sh {lint|type|comments|identifiers|test [pytest args...]}"
  exit 2
}

[ $# -ge 1 ] || usage
cmd=$1
shift

case "$cmd" in
  lint)
    run ruff check src tests tools
    ;;
  type)
    run mypy --platform darwin src
    ;;
  comments)
    run python tools/check_comments.py
    ;;
  identifiers)
    run python tools/check_identifiers.py
    ;;
  test)
    if [ $# -eq 0 ]; then
      set -- tests/unit tests/engine tests/integration tests/shadow tests/test_handoff_claim.py
      # Python 3.11 lets a thread die at start when coverage installs its trace
      # hook while another install is in progress (CPython gh-98257), so a job
      # on that version can run without coverage.
      if [ "${SCA_PYTEST_COVERAGE:-1}" != "0" ]; then
        set -- "$@" --cov=slack_cli_agent --cov-report=term:skip-covered --cov-report=markdown:coverage.md
      fi
    fi
    # Overrides the -n of pyproject addopts while a -n among the caller's
    # arguments, which comes later, still wins.
    workers=()
    if [ -n "${SCA_PYTEST_WORKERS:-}" ]; then
      workers=(-n "$SCA_PYTEST_WORKERS")
    fi
    run python -m pytest -q -p no:cacheprovider -o faulthandler_timeout=180 ${workers[@]+"${workers[@]}"} "$@"
    ;;
  *)
    usage
    ;;
esac
