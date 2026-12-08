#!/bin/bash
# Registers a bot with launchd to run continuously. ingress (Slack receive) and worker
# (processing) start separately. They restart when they die and start at login.
#
#   tools/register-launchd.sh <name> [role...]
#
# With no role, ingress and worker are registered. supervisor watches for restart-request
# markers and restarts (its command is slack-cli-agent supervise). To add only a supervisor
# to a running bot, pass supervisor as the only role; ingress and worker are not booted
# out. If the state directory is not ~/.<name>, pass it as STATE_DIR.
#
# The web console is not started here: it shows all bots, so tying it to a bot would
# take it down with that bot. Use tools/register-console.sh.
set -e
NAME=$1
[ -z "$NAME" ] && { sed -n '2,13p' "$0"; exit 2; }
shift
ROLES=${*:-ingress worker}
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
  cat > ~/Library/LaunchAgents/local.$NAME.$role.plist <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>local.$NAME.$role</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$SD/run.sh</string><string>$cmd</string>$extra</array>
  <key>RunAtLoad</key><true/>
  <!-- KeepAlive 를 참으로 두면 설정 오류로 못 뜨는 봇이 ThrottleInterval
       주기로 영원히 재기동한다. 표식이 없을 때만 살려 두어 설정 오류는 한 번
       기록되고 멈추게 하고, 프로세스 충돌 같은 런타임 실패는 그대로 복구되게
       한다. 표식은 run.sh 가 종료코드 78 을 받았을 때 남긴다 (sca-y4q).
       표식을 만든 직후 한 번 더 뜨는 것은 정상이다 - launchd 의 경로 감시는
       경합에 취약하다고 man 5 launchd.plist 가 밝히고 있고, 실측으로도
       2회 기동 뒤 멈췄다. -->
  <key>KeepAlive</key>
  <dict>
    <key>PathState</key>
    <dict><key>$SD/preflight-blocked/$role</key><false/></dict>
  </dict>
  <key>ThrottleInterval</key><integer>10</integer>
  <!-- 기본값 20초가 지나면 launchd 가 KILL 한다. worker 는 TERM 뒤 진행 중 작업을
       최대 330초 기다리고 run.sh 는 345초 뒤 KILL 한다. 그보다 길게 둔다 (H67). -->
  <key>ExitTimeOut</key><integer>360</integer>
  <key>WorkingDirectory</key><string>$SD</string>
  <key>StandardOutPath</key><string>$SD/logs/$role.out.log</string>
  <key>StandardErrorPath</key><string>$SD/logs/$role.err.log</string>
</dict>
</plist>
EOF
  launchctl bootout gui/$(id -u)/local.$NAME.$role 2>/dev/null || true
# Re-registering over an old block marker keeps the bot down even with fixed config.
# Remove it right before bootstrapping that role: clearing all markers up front would
# revive other roles unintentionally if re-registration fails midway.
  rm -f "$SD/preflight-blocked/$role"
# bootout is asynchronous. Bootstrapping the same label while the process remains
# fails with "5: Input/output error", and since bootout already finished, the role is
# left missing from the domain.
  local tries=${BOOTOUT_WAIT_TRIES:-100}
  while [ "$tries" -gt 0 ] && launchctl print gui/$(id -u)/local.$NAME.$role >/dev/null 2>&1; do
    sleep "${BOOTOUT_POLL_SEC:-0.2}"
    tries=$((tries - 1))
  done
  if ! launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.$NAME.$role.plist; then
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
