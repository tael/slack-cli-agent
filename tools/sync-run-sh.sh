#!/bin/bash
# Re-lays an existing bot's launch wrapper from the repo template.
#
#   tools/sync-run-sh.sh <name> [<name> ...]
#
# Fixing only new-bot.sh protects only newly created bots; running bots keep the old
# version and lack shared behavior such as the block marker.
#
# The previous version is kept as run.sh.bak: bots may carry hand edits that must be
# comparable before overwriting. If the rendered result is already identical, do
# nothing - a second sync would overwrite run.sh.bak with the synced version and lose
# the hand-edited original.
set -e
REPO=$(cd "$(dirname "$0")/.." && pwd)
[ $# -eq 0 ] && { sed -n '2,12p' "$0"; exit 2; }
PROFILE_DIR=$("$REPO/tools/profile-dir.sh")

for NAME in "$@"; do
  D="$HOME/.$NAME"
  [ -d "$D" ] || { echo "$NAME : 상태 디렉터리가 없다 : $D"; exit 1; }
  DISPLAY=$(python3 -c "
import json, sys
from pathlib import Path
p = Path('$PROFILE_DIR/$NAME.json')
print(json.loads(p.read_text(encoding='utf-8')).get('display_name', '$NAME') if p.is_file() else '$NAME')
")
  RENDERED=$(sed -e "s|__NAME__|$NAME|g" -e "s|__DISPLAY__|$DISPLAY|g" -e "s|__REPO__|$REPO|g" \
    -e "s|__PROFILE_DIR__|$PROFILE_DIR|g" "$REPO/tools/templates/run.sh")
  if [ -f "$D/run.sh" ] && [ "$RENDERED" = "$(cat "$D/run.sh")" ]; then
    echo "$NAME : 이미 같다. 건드리지 않았다"
    continue
  fi
  [ -f "$D/run.sh" ] && cp "$D/run.sh" "$D/run.sh.bak"
  printf '%s\n' "$RENDERED" > "$D/run.sh"
  chmod +x "$D/run.sh"
  echo "$NAME : 갱신했다. 이전 판은 $D/run.sh.bak"
done

echo
echo "반영하려면 재기동한다:"
for NAME in "$@"; do
  echo "  launchctl kickstart -k gui/\$(id -u)/local.$NAME.worker"
  echo "  launchctl kickstart -k gui/\$(id -u)/local.$NAME.ingress"
done
