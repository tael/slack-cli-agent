#!/bin/bash
# Restarts bots and measures whether a mention gets all the way to a reply.
#
#     tools/restart-and-probe.sh [bot-name...]
#
# The preflight gate checks only config and credentials. The path from receiving a
# Slack event to producing a reply is not verified by a successful start.
#
# Not wired into launchd or run.sh: one probe costs an engine call and a test-channel
# post, and a Slack round trip in the startup verdict would let network trouble block
# startup. It is a command the person deploying runs.
#
# Identifiers are ASCII: bash 3.2 on macOS rejects non-ASCII variable names.
set -uo pipefail

LAUNCHCTL="${LAUNCHCTL:-/bin/launchctl}"
PROBE="${PROBE:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/test-channel-probe.py}"
QUESTION="${RESTART_PROBE_TEXT:-지금 UTC 시각만 한 줄로 답해라}"
WARMUP="${RESTART_PROBE_WARMUP_SEC:-5}"

bots=("$@")
# No names hardcoded: default is the profiles (repo profiles/ and the installed profile
# directory) whose state directory exists on this machine.
if [ ${#bots[@]} -eq 0 ]; then
  TOOLS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  REPO_DIR="$(cd "$TOOLS_DIR/.." && pwd)"
  INSTALLED_DIR="$("$TOOLS_DIR/profile-dir.sh" 2>/dev/null)"
  while IFS= read -r name; do
    [ -n "$name" ] && bots+=("$name")
  done < <(python3 - "$REPO_DIR/profiles" "$INSTALLED_DIR" <<'PY'
import json, sys
from pathlib import Path
seen = set()
for base in sys.argv[1:]:
    if not base:
        continue
    for p in sorted(Path(base).glob("*.json")):
        if p.stem.startswith("example") or p.stem in seen:
            continue
        try:
            raw = json.loads(p.read_text(encoding="utf-8")).get("state_dir") or f"~/.{p.stem}"
        except Exception:
            continue
        if Path(raw).expanduser().is_dir():
            seen.add(p.stem)
            print(p.stem)
PY
)
fi

# Exit code when the probe tool could not reach Slack; the place to fix differs from a
# bot failure (TRANSPORT_EXIT in tools/test-channel-probe.py).
TRANSPORT_EXIT=5

# Keep the first failure code. Collapsing all to 1 makes bot failure, undelivered
# mention and timeout look the same, losing why the probe tool uses distinct codes.
failed=0
unreachable=0
results=()
for bot in "${bots[@]}"; do
  for service in ingress worker; do
    "$LAUNCHCTL" kickstart -k "gui/$(id -u)/local.$bot.$service" >/dev/null 2>&1
  done
# A mention sent before the receiver reopens its socket is missed.
  sleep "$WARMUP"

  "$PROBE" "$bot" "$QUESTION" < /dev/null
  code=$?
  if [ "$code" -eq "$TRANSPORT_EXIT" ]; then
    results+=("$bot : 슬랙에 못 닿음 (종료코드 $code)")
    unreachable=1
  else
    results+=("$bot : 종료코드 $code")
    if [ "$code" -ne 0 ] && [ "$failed" -eq 0 ]; then
      failed="$code"
    fi
  fi
done

echo "--- 재기동 뒤 점검 결과 ---"
for line in "${results[@]}"; do
  echo "$line"
done
# Any bot-side failure wins. If only unmeasured cases remain, exit with a separate
# code so automation can choose between retrying and investigating the cause.
if [ "$failed" -ne 0 ]; then
  exit "$failed"
fi
exit "$([ "$unreachable" -ne 0 ] && echo "$TRANSPORT_EXIT" || echo 0)"
