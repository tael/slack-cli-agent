#!/bin/bash
# Registers the daily manifest audit with launchd.
#
#   tools/register-manifest-audit.sh [<sending-bot>]
#
# Without the argument the bot comes from SCA_BOT_NAME; with neither, it stops. The plist
# passes the bot as an argument, so a registered job does not depend on the environment.
#
# Independent of bot startup: tying it to a bot would remove the audit when that bot is taken down.
set -e
BOT="${1:-${SCA_BOT_NAME:-}}"
if [ -z "$BOT" ]; then
    echo "보내는 봇 이름을 인자나 환경변수 SCA_BOT_NAME 으로 준다" >&2
    exit 2
fi
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/local.manifest-audit.plist"
mkdir -p ~/Library/LaunchAgents "$HOME/.$BOT/logs"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>local.manifest-audit</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$REPO/tools/manifest-audit.sh</string><string>$BOT</string></array>
  <!-- Once a day: the Slack settings this compares are changed by hand, and a
       shorter interval reports one unchanged difference again and again. -->
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>10</integer><key>Minute</key><integer>0</integer></dict>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>StandardOutPath</key><string>$HOME/.$BOT/logs/manifest-audit.out.log</string>
  <key>StandardErrorPath</key><string>$HOME/.$BOT/logs/manifest-audit.err.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/$UID/local.manifest-audit" 2>/dev/null || true
launchctl bootstrap "gui/$UID" "$PLIST"
echo "local.manifest-audit 등록했다 - 매일 10:00, 보내는봇=$BOT"
