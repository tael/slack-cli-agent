#!/bin/bash
# __DISPLAY__ bot launcher. launchd calls this script.
#
# Generated from tools/templates/run.sh. To change it, edit the repo template and
# re-lay with tools/new-bot.sh or tools/sync-run-sh.sh; editing here makes bots diverge.
set -e
D="$HOME/.__NAME__"
ROLE="$1"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

# Token locations differ per bot: some use the old form (.slack_*_token), some use
# credentials.json. Pass only those that exist; otherwise the main process reads the
# credentials file.
if [ -f "$D/.slack_bot_token" ]; then SLACK_BOT_TOKEN=$(cat "$D/.slack_bot_token"); export SLACK_BOT_TOKEN; fi
if [ -f "$D/.slack_app_token" ]; then SLACK_APP_TOKEN=$(cat "$D/.slack_app_token"); export SLACK_APP_TOKEN; fi

# Claude account switching. The worker re-reads the token this file points to on every
# turn. With no account file the engine behaves as before.
export CLAUDE_ACCOUNT_FILE="$D/claude_account"
export CLAUDE_TOKEN_DIRS="$D/claude-tokens"

# Exit code for a config error that stops startup: EX_CONFIG from sysexits.h.
# Limit: if this marker cannot be written (disk full, permissions) no block applies and
# restarts continue; in that case only log the reason to stderr so logs can tell.
BLOCKED_EXIT=78

# No exec: it would replace this shell with the main process and leave no place to
# record the block marker from its exit code. Start it as a child and wait.
#
# stdin is /dev/null. Engine CLIs (codex exec, claude -p) read stdin first even when
# the prompt is an argument; an inherited open stdin never gets EOF and hangs.
# A non-interactive shell already gives & a /dev/null, but do not rely on that rule.
"$D/venv/bin/slack-cli-agent" "$@" --profile __NAME__ --profile-dir "__PROFILE_DIR__" < /dev/null &
CHILD=$!

# Block idle system sleep while the main process runs. -s applies only on AC power;
# on battery it sleeps as usual. Clamshell sleep is not prevented (pmset disablesleep,
# needs sudo). Attach with -w instead of wrapping the main process: wrapping makes
# CHILD be caffeinate, so the TERM below would not reach the main process. -w releases
# by itself when the main pid ends. If caffeinate is missing or fails, startup continues.
CAFFEINATE="${CAFFEINATE:-/usr/bin/caffeinate}"
if [ -x "$CAFFEINATE" ]; then
  "$CAFFEINATE" -s -w "$CHILD" < /dev/null > /dev/null 2>&1 &
fi

# launchd's SIGTERM reaches only this shell. Without forwarding, the main process
# survives holding the socket. This is the price of dropping exec.
#
# KILL after the grace too: if the main process ignores TERM, the wait below never
# returns, and launchd sees the service as neither dead nor alive - neither restart
# nor stop works.
#
# The grace must exceed the worker's wait for in-flight work
# (RuntimeSettings.shutdown_grace_sec, 330s). Shorter, and this kills the worker while
# it is finishing its turn, leaving that turn stuck in the queue. launchd's ExitTimeOut
# must be longer still (tools/register-launchd.sh).
SHUTDOWN_GRACE_SEC="${SHUTDOWN_GRACE_SEC:-345}"
# shellcheck disable=SC2329  # runs through the trap below
_shutdown() {
  kill -TERM "$CHILD" 2>/dev/null || return 0
  # One timer only: a repeated signal must not restart the grace or orphan an earlier timer.
  [ -z "${KILLER:-}" ] || return 0
  # One process with no children, so SIGKILL removes the whole timer at any moment. A
  # subshell around sleep leaves the sleep behind when cleanup follows right after the fork.
  perl -e 'select(undef, undef, undef, $ARGV[0]); kill "KILL", $ARGV[1]' \
    "$SHUTDOWN_GRACE_SEC" "$CHILD" &
  KILLER=$!
}
trap _shutdown TERM INT HUP

# Under set -e, a non-zero wait would end the shell at once and skip what follows.
set +e
# A trapped signal ends wait early, any number of times. Keep waiting while the child
# exists, then collect its real exit code.
while kill -0 "$CHILD" 2>/dev/null; do
  wait "$CHILD" 2>/dev/null
done
wait "$CHILD" 2>/dev/null
CODE=$?
# If the main process ended within the grace, reap the KILL waiter. Left alone it
# lives on and could send KILL to an unrelated process that reused the pid.
if [ -n "${KILLER:-}" ]; then
  # KILL, not TERM: a TERM sent before the timer has exec'd can be lost.
  kill -KILL "$KILLER" 2>/dev/null
  wait "$KILLER" 2>/dev/null
fi
set -e

# Leave the marker only for roles launchd calls. If a person running `run.sh preflight`
# to check status got 78 and that also became a marker, the bot would stay down
# because it was inspected.
#
# The first argument is the slack-cli-agent command name. Name the marker after the
# launchd role: the plist PathState and tools/unblock.sh look at role names. For the
# supervisor the role is supervisor and the command is supervise; using it as-is would
# put the marker where nothing watches, and it would respawn every 10 seconds.
case "$ROLE" in
  worker|ingress) ;;
  supervise) ROLE=supervisor ;;
  *) exit "$CODE" ;;
esac

if [ "$CODE" = "$BLOCKED_EXIT" ]; then
  if ! mkdir -p "$D/preflight-blocked" 2>/dev/null; then
    echo "차단 표식을 만들 자리를 확보하지 못했다 : $D/preflight-blocked - 재기동이 계속된다" >&2
    exit "$CODE"
  fi
# Write to a temp file and move it. If launchd sees a half-written marker, the block
# applies but a person cannot read the reason.
  TMP="$D/preflight-blocked/.$ROLE.$$"
  if ! {
    echo "시각      $(date '+%Y-%m-%d %H:%M:%S %z')"
    echo "역할      $ROLE"
    echo "종료코드  $CODE (EX_CONFIG - 설정 오류로 기동을 멈췄다)"
    echo "명령      $D/run.sh $*"
    echo "점검결과  $D/logs/$ROLE.out.log 에 어느 점검이 막았는지 있다"
    echo "오류      $D/logs/$ROLE.err.log"
    echo
    echo "고친 뒤 이 파일을 지우고 다시 띄운다:"
    echo "  $D/run.sh preflight"
    echo "  tools/unblock.sh __NAME__ $ROLE"
  } > "$TMP" 2>/dev/null || ! mv "$TMP" "$D/preflight-blocked/$ROLE"; then
    # If the write succeeded but only mv failed, temp files pile up on every restart.
    rm -f "$TMP"
    echo "차단 표식을 쓰지 못했다 : $D/preflight-blocked/$ROLE - 재기동이 계속된다" >&2
  fi
fi

exit "$CODE"
