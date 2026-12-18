#!/bin/bash
# Registers a bot with launchd to run continuously. ingress (Slack receive) and worker
# (processing) start separately. They restart when they die and start at login.
#
#   tools/register-launchd.sh <name> [role...]
#
# With no role, ingress, worker and supervisor are registered. supervisor watches for
# restart-request markers and restarts (its command is slack-cli-agent supervise); without
# it a merge never restarts the bot and scripts/autosync.sh skips it. To add only a
# supervisor to a running bot, pass supervisor as the only role; ingress and worker are not
# booted out. If the state directory is not ~/.<name>, pass it as STATE_DIR.
#
# The web console is not started here: it shows all bots, so tying it to a bot would
# take it down with that bot. Use tools/register-console.sh.
set -e
NAME=$1
[ -z "$NAME" ] && { sed -n '2,13p' "$0"; exit 2; }
shift
ROLES=${*:-ingress worker supervisor}
for role in $ROLES; do
  case "$role" in
    ingress|worker|supervisor) ;;
    *) echo "모르는 역할 : $role (ingress, worker, supervisor 중 하나)" >&2; exit 2 ;;
  esac
done
SD=${STATE_DIR:-$HOME/.$NAME}
mkdir -p ~/Library/LaunchAgents "$SD/logs"

gen() {
  local role=$1 extra=$2 cmd=$1
# The role name is the label and log name; run.sh passes its last argument as-is to
# the slack-cli-agent command. The supervisor's command name is supervise.
  [ "$role" = supervisor ] && cmd=supervise
  cat > ~/Library/LaunchAgents/"local.$NAME.$role.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>local.$NAME.$role</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$SD/run.sh</string><string>$cmd</string>$extra</array>
  <key>RunAtLoad</key><true/>
  <!-- Gated on the marker file rather than plain true: a bot that cannot start
       for a config reason would otherwise restart forever at ThrottleInterval.
       run.sh writes the marker when the preflight exits EX_CONFIG, so a config
       error is recorded once and stops while a runtime crash still recovers.
       One extra start right after the marker appears is expected, because man 5
       launchd.plist says the path watch is race-prone. -->
  <key>KeepAlive</key>
  <dict>
    <key>PathState</key>
    <dict><key>$SD/preflight-blocked/$role</key><false/></dict>
  </dict>
  <key>ThrottleInterval</key><integer>10</integer>
  <!-- launchd KILLs after this, and the default is shorter than the worker's own
       shutdown: it waits for the request in flight and run.sh kills after that.
       This has to outlast the wrapper's kill delay or launchd kills first. -->
  <key>ExitTimeOut</key><integer>360</integer>
  <key>WorkingDirectory</key><string>$SD</string>
  <key>StandardOutPath</key><string>$SD/logs/$role.out.log</string>
  <key>StandardErrorPath</key><string>$SD/logs/$role.err.log</string>
</dict>
</plist>
EOF
  launchctl bootout "gui/$(id -u)/local.$NAME.$role" 2>/dev/null || true
# Re-registering over an old block marker keeps the bot down even with fixed config.
# Remove it right before bootstrapping that role: clearing all markers up front would
# revive other roles unintentionally if re-registration fails midway.
  rm -f "$SD/preflight-blocked/$role"
# bootout is asynchronous. Bootstrapping the same label while the process remains
# fails with "5: Input/output error", and since bootout already finished, the role is
# left missing from the domain.
  local tries=${BOOTOUT_WAIT_TRIES:-100}
  while [ "$tries" -gt 0 ] && launchctl print "gui/$(id -u)/local.$NAME.$role" >/dev/null 2>&1; do
    sleep "${BOOTOUT_POLL_SEC:-0.2}"
    tries=$((tries - 1))
  done
  if ! launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/"local.$NAME.$role.plist"; then
    echo "$NAME.$role : bootstrap 이 실패했다. 이 역할은 등록되지 않았다" >&2
    return 1
  fi
}

for role in $ROLES; do
  gen "$role" ""
done

# Status is not settled right after registration. Tests shorten this wait.
sleep "${REGISTER_SETTLE_SEC:-8}"
echo "== 상태"
launchctl list | grep "local.$NAME" || echo "  등록 실패"
echo
echo "두 번째 칸이 0 이 아니면 그 값이 마지막 종료 코드다. 로그를 본다:"
echo "  tail $SD/logs/*.err.log"
