#!/usr/bin/env bash
# Builds the release wheel and the constraints file into dist/.
#
# The wheel carries its commit twice (BUILD_COMMIT and the local version), so the
# commit is passed in explicitly: the workflow_run checkout may sit on another HEAD.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

commit="${SCA_BUILD_COMMIT:-$(git rev-parse HEAD)}"
export SCA_BUILD_COMMIT="$commit"

rm -rf dist
# Without --wheel uv builds an sdist first, and an sdist has no .git to read.
uv build --wheel --out-dir dist
uv export --locked --no-dev --no-emit-project --no-hashes --no-annotate --no-header \
  --output-file dist/constraints.txt

python3 -I - "$commit" <<'PY'
import glob
import sys
import zipfile

commit = sys.argv[1]
(wheel,) = glob.glob("dist/*.whl")
with zipfile.ZipFile(wheel) as archive:
    stamp = archive.read("slack_cli_agent/BUILD_COMMIT").decode().strip()
if stamp != commit:
    sys.exit(f"wheel carries {stamp}, expected {commit}")
print(f"{wheel} {stamp}")
PY
grep -q '^slack-sdk==' dist/constraints.txt
