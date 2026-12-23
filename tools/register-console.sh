#!/bin/bash
# Registers the web console with launchd to run continuously.
#
# The console shows all bots together, so it is not tied to any one bot (it was once
# registered as local.asuka.web and went down with that bot). Its state directory
# and venv are also separate from the bots'.
#
# The mametchi dashboard (mametchi-slack-bot/dashboard) reads only ~/.mametchi, so it
# cannot show the other bot's metrics; this console replaces it. The dashboard uses
# the same port 8787, so on a port clash this stops without registering.
#
#   tools/register-console.sh [port]
#
# Environment variables
#   CONSOLE_PROFILE_DIRS  colon-separated profile directories. Default <repo>/profiles.
#                         A directory with no bot profile (<name>.json, excluding example)
#                         is rejected: a worktree copy's profiles/ holds only the
#                         example, so another bot would be missing from the console
#   CONSOLE_HEALTH_TIMEOUT_SEC  max wait for the startup check. Default 20
#   CONSOLE_HEALTH_POLL_SEC  startup check interval. Default 1
#   LAUNCHCTL, LSOF, CURL  test doubles
set -e
PORT=${1:-8787}
REPO=$(cd "$(dirname "$0")/.." && pwd)
D="$HOME/.console"
LABEL=local.console.web
LAUNCHCTL=${LAUNCHCTL:-launchctl}
LSOF=${LSOF:-lsof}
CURL=${CURL:-curl}
HEALTH_TIMEOUT=${CONSOLE_HEALTH_TIMEOUT_SEC:-20}
HEALTH_POLL=${CONSOLE_HEALTH_POLL_SEC:-1}
HEALTH_TRIES=$(awk -v t="$HEALTH_TIMEOUT" -v p="$HEALTH_POLL" 'BEGIN { print int(t / p) }')

fail() { echo "  $*" >&2; exit 1; }

# Without any bot profile the console comes up with an empty list.
IFS=: read -r -a PROFILE_DIRS <<< "${CONSOLE_PROFILE_DIRS:-$("$REPO/tools/profile-dir.sh")}"
PROFILE_ARGS=""
for dir in "${PROFILE_DIRS[@]}"; do
  [ -d "$dir" ] || fail "프로필 디렉터리가 없다 : $dir"
  found=$(find "$dir" -maxdepth 1 -name '*.json' ! -name '*.example.json' | head -1)
  [ -n "$found" ] || fail "봇 프로필(<이름>.json)이 없는 디렉터리다 : $dir. 봇 프로필이 있는 디렉터리를 CONSOLE_PROFILE_DIRS 로 준다"
  PROFILE_ARGS="$PROFILE_ARGS --profile-dir \"$dir\""
done

mkdir -p "$D/logs" "$HOME/Library/LaunchAgents"

# The venv installs this repo as editable. If it was installed from another path,
# reinstall; otherwise it keeps reading code from a deleted worktree.
if [ ! -x "$D/venv/bin/slack-cli-agent" ] || [ "$(cat "$D/repo" 2>/dev/null)" != "$REPO" ]; then
  if [ ! -x "$D/venv/bin/python" ]; then
    VENV_PYTHON=$("$REPO/tools/venv-python.sh")
    "$VENV_PYTHON" -m venv "$D/venv"
  fi
  "$D/venv/bin/pip" install -q -e "$REPO"
  echo "$REPO" > "$D/repo"
fi

cat > "$D/run.sh" <<EOF
#!/bin/bash
# No Slack token is used; the console only reads and writes files.
set -e
export PATH="\$HOME/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
exec "$D/venv/bin/slack-cli-agent" web$PROFILE_ARGS "\$@"
EOF
chmod +x "$D/run.sh"

PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$D/run.sh</string><string>--port</string><string>$PORT</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>WorkingDirectory</key><string>$D</string>
  <key>StandardOutPath</key><string>$D/logs/web.out.log</string>
  <key>StandardErrorPath</key><string>$D/logs/web.err.log</string>
</dict>
</plist>
EOF

# If the port is still held after taking down the previous console, it is another process.
"$LAUNCHCTL" bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
holder=$("$LSOF" -nP -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null || true)
if [ -n "$holder" ]; then
  fail "포트 $PORT 을 다른 프로세스(PID $(echo "$holder" | tr '\n' ' '))가 쓰고 있어 등록하지 않았다. 마메치 대시보드라면 내리거나 다른 포트를 인자로 준다"
fi

"$LAUNCHCTL" bootstrap "gui/$(id -u)" "$PLIST"

# A name in launchctl list does not prove bind succeeded (it restarts in a loop); check over HTTP.
URL="http://127.0.0.1:$PORT"
tries=0
until "$CURL" -fsS -m 2 "$URL/api/health" 2>/dev/null | grep -q '"ok"'; do
  if [ "$tries" -ge "$HEALTH_TRIES" ]; then
# Leaving the registration makes it restart in a loop on bind failure; unload it and stop.
    "$LAUNCHCTL" bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    fail "기동 확인 실패 : $URL/api/health 가 ${HEALTH_TIMEOUT}초 안에 응답하지 않아 등록을 해제했다. 로그 $D/logs/web.err.log"
  fi
  sleep "$HEALTH_POLL"
  tries=$((tries + 1))
done

echo "  $URL/"
echo "  봇 목록 : $("$CURL" -fsS -m 5 "$URL/api/bots" 2>/dev/null || echo '조회 실패')"
