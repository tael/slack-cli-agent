#!/usr/bin/env bash
# Prints the interpreter whose version equals .python-version, for scripts that
# create a venv. PATH python3 is whatever the host updated to last, so it is
# never used.
#
#   SCA_PYTHON       interpreter to use instead of searching; must match too
#   SCA_BREW_PREFIX  Homebrew prefix, for a keg that is not linked into bin
set -euo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
pinned=$(tr -d '[:space:]' < "$repo/.python-version")
minor=${pinned%.*}

matches() {
  [ -x "$1" ] && [ "$("$1" -I -c 'import platform; print(platform.python_version())' 2>/dev/null)" = "$pinned" ]
}

if [ -n "${SCA_PYTHON:-}" ]; then
  candidates=("$SCA_PYTHON")
else
  candidates=(
    "$(command -v "python$minor" || true)"
    "${SCA_BREW_PREFIX:-/opt/homebrew}/opt/python@$minor/bin/python$minor"
    "$(command -v uv >/dev/null 2>&1 && uv python find --no-project "$pinned" 2>/dev/null || true)"
  )
fi

for candidate in "${candidates[@]}"; do
  if [ -n "$candidate" ] && matches "$candidate"; then
    echo "$candidate"
    exit 0
  fi
done

echo >&2 "Python $pinned 를 찾지 못했다. 설치한 뒤 SCA_PYTHON 에 실행 파일 경로를 주고 다시 실행한다"
exit 1
