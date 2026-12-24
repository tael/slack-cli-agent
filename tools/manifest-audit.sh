#!/bin/bash
# Compares the manifests of all registered Slack apps against the canonical one and,
# on any difference, DMs the owner. launchd calls it once a day.
#
#   tools/manifest-audit.sh [<sending-bot>]
#
# Without the argument the bot comes from SCA_BOT_NAME; with neither, it stops.
#
# Not on the bot startup path. A failure leaves the bots running: a lookup failing from a
# Slack outage cannot be told apart here from drifted settings, so a person decides.
set -u
REPO="$(cd "$(dirname "$0")/.." && pwd)"
BOT="${1:-${SCA_BOT_NAME:-}}"
if [ -z "$BOT" ]; then
    echo "보내는 봇 이름을 인자나 환경변수 SCA_BOT_NAME 으로 준다" >&2
    exit 2
fi
LOG="$HOME/.$BOT/logs/manifest-audit.log"
mkdir -p "$(dirname "$LOG")"

OUT=$("$REPO/tools/slack-app.py" audit 2>&1)
CODE=$?
printf '%s  종료코드=%s\n%s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$CODE" "$OUT" >> "$LOG"

# Log the all-clear too: if the success path is silent, one failure line reads as
# covering everything after it.
audit_engine_settings() {
    # install-settings.py skips files that already exist, so a template fix never
    # reaches a running bot on its own (2026-11-18: ~/.claude deny left on a running bot for 9 days).
    local profile bot drift="" out
    for profile in "$("$REPO/tools/profile-dir.sh")"/*.json; do
        bot="$(basename "$profile" .json)"
        [ -f "$HOME/.$bot/engine/settings-claude.json" ] || continue
        out=$("$REPO/tools/install-settings.py" "$bot" --check 2>&1) || drift+="$out"$'\n'
    done
    printf '%s  엔진 settings 대조\n%s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "${drift:-어긋남 없음}" >> "$LOG"
    [ -z "$drift" ] && return 0
    "$REPO/tools/notify-owner.py" "$BOT" "봇 엔진 settings 가 본보기와 다릅니다.

$drift
확인: tools/install-settings.py <봇> --check" >> "$LOG" 2>&1
}
audit_engine_settings

[ "$CODE" -eq 0 ] && exit 0

"$REPO/tools/notify-owner.py" "$BOT" "슬랙 앱 설정이 정본과 다릅니다.

$OUT

반영하려면: tools/slack-app.py update example <app_id> slack-apps/<이름>.json" >> "$LOG" 2>&1
exit 0
