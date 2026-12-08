#!/bin/bash
# Clears the startup-block marker and starts that role again.
#
#   tools/unblock.sh <name> [worker|ingress|supervisor]
#
# With no role it handles worker and ingress; pass supervisor separately.
# Call this after fixing the config error.
#
# While the marker exists launchd's KeepAlive condition is false, so the role will not
# start by itself. kickstart ignores that condition, so always clear the marker first:
# in the other order it ends with 78 again and a new marker appears.
set -e
NAME=$1
[ -z "$NAME" ] && { sed -n '2,10p' "$0"; exit 2; }
ROLES=${2:-"worker ingress"}
D="$HOME/.$NAME"

for ROLE in $ROLES; do
  MARK="$D/preflight-blocked/$ROLE"
  if [ -f "$MARK" ]; then
    echo "== $NAME.$ROLE 차단 사유"
    sed 's/^/   /' "$MARK"
    rm -f "$MARK"
  else
    echo "== $NAME.$ROLE : 표식 없음"
  fi
# On failure, do not restore the marker; fail as is. Quietly pretending to recover
# would make people hunt again for why it did not start.
  launchctl kickstart -k "gui/$(id -u)/local.$NAME.$ROLE"
  echo "   다시 띄웠다"
done
