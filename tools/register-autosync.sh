#!/bin/bash
# Registers scripts/autosync.sh of this checkout to run every 5 minutes:
# a launchd agent on macOS, a systemd timer on Linux (a user timer unless run as root).
#
#   tools/register-autosync.sh
#
# SLACK_CLI_AGENT_PROFILE_DIR, when set here, is passed on so the owner notice
# finds the bot profile on hosts that keep profiles outside ~/.config.
set -e
CO="$(cd "$(dirname "$0")/.." && pwd)"
SCRIPT="$CO/scripts/autosync.sh"
PROFILE_ENV="${SLACK_CLI_AGENT_PROFILE_DIR:-}"

if [ "$(uname)" = "Darwin" ]; then
  PLIST="$HOME/Library/LaunchAgents/local.sca-autosync.plist"
  LOG="$HOME/Library/Logs/sca-autosync.log"
  mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>local.sca-autosync</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$SCRIPT</string></array>
  <key>StartInterval</key><integer>300</integer>
  <key>RunAtLoad</key><true/>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>SLACK_CLI_AGENT_PROFILE_DIR</key><string>$PROFILE_ENV</string>
  </dict>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
EOF
  launchctl bootout "gui/$(id -u)/local.sca-autosync" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  echo "local.sca-autosync 등록 : 5분마다 $SCRIPT, 로그 $LOG"
else
  if [ "$(id -u)" = 0 ]; then
    UNIT=/etc/systemd/system/sca-autosync
    SCOPE=""
  else
    UNIT="$HOME/.config/systemd/user/sca-autosync"
    SCOPE="--user"
    mkdir -p "$(dirname "$UNIT")"
  fi
  cat > "$UNIT.service" <<EOF
[Unit]
Description=slack-cli-agent checkout sync to origin/main

[Service]
Type=oneshot
Environment=HOME=$HOME
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=SLACK_CLI_AGENT_PROFILE_DIR=$PROFILE_ENV
ExecStart=/bin/bash $SCRIPT
EOF
  cat > "$UNIT.timer" <<EOF
[Unit]
Description=Run sca-autosync every 5 minutes

[Timer]
OnBootSec=2min
OnUnitInactiveSec=5min

[Install]
WantedBy=timers.target
EOF
  systemctl $SCOPE daemon-reload
  systemctl $SCOPE enable --now sca-autosync.timer
  echo "sca-autosync.timer 등록 : 5분마다 $SCRIPT, 로그 journalctl ${SCOPE:+$SCOPE }-u sca-autosync"
  [ -z "$SCOPE" ] || echo "로그인하지 않아도 돌게 하려면 loginctl enable-linger 를 켠다"
fi
