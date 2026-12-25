#!/bin/bash
# Registers tools/issue_manager.py of this checkout as a service that is always restarted:
# a launchd agent on macOS, a systemd user service on Linux.
#
#   SCA_HOST_ALIAS=<alias> [SCA_CONCURRENT_RUNS=<count>] tools/register-issue-manager.sh [--print]
#
# The daemon needs no bot: owner reports go out through tools/agent_bus_issue_bridge.py.
# Sets core.hooksPath of this checkout to .beads/hooks when unset.
# --print writes the service file to stdout and changes nothing. SCA_GH_REPO, when set here,
# is passed on to rehearse against a practice repository. Without SCA_CONCURRENT_RUNS the count
# in the installed service file is kept; with none there the daemon runs one issue at a time.
set -euo pipefail
CO="$(cd "$(dirname "$0")/.." && pwd)"
SCRIPT="$CO/tools/issue_manager.py"
# The tool imports the package, whose dependencies only this environment has.
PYTHON="$CO/.venv/bin/python"
ALIAS="${SCA_HOST_ALIAS:-}"
GH_REPO_OVERRIDE="${SCA_GH_REPO:-}"
RUNS="${SCA_CONCURRENT_RUNS:-}"
PLIST="$HOME/Library/LaunchAgents/local.sca-issue-manager.plist"
UNIT="$HOME/.config/systemd/user/sca-issue-manager.service"
PRINT=0
[ "${1:-}" = "--print" ] && PRINT=1

# An alias, never the real hostname: it becomes a label in a public repository.
if ! [[ "$ALIAS" =~ ^[A-Za-z0-9][A-Za-z0-9-]{0,31}$ ]]; then
  echo "SCA_HOST_ALIAS 에 32자 이하 영문·숫자·- 값을 준다" >&2
  exit 2
fi

if [ -n "$RUNS" ] && ! [[ "$RUNS" =~ ^[1-9][0-9]*$ ]]; then
  echo "SCA_CONCURRENT_RUNS 에 1 이상의 정수를 준다" >&2
  exit 2
fi

installed_runs() {
  if [ "$(uname)" = "Darwin" ]; then
    [ -f "$PLIST" ] || return 0
    # Joined into one line: plist editors move the value below its key.
    tr -d '\n' < "$PLIST" |
      sed -n 's|.*<key>SCA_CONCURRENT_RUNS</key>[[:space:]]*<string>\([1-9][0-9]*\)</string>.*|\1|p'
  else
    [ -f "$UNIT" ] || return 0
    sed -n 's/^Environment=SCA_CONCURRENT_RUNS=\([1-9][0-9]*\)$/\1/p' "$UNIT"
  fi
}
[ -n "$RUNS" ] || RUNS="$(installed_runs)"

plist() {
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>local.sca-issue-manager</string>
  <key>ProgramArguments</key>
  <array><string>$PYTHON</string><string>$SCRIPT</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <!-- Longer than the child's grace period plus one gh call already in flight. -->
  <key>ExitTimeOut</key><integer>180</integer>
  <key>WorkingDirectory</key><string>$CO</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
    <key>SCA_HOST_ALIAS</key><string>$ALIAS</string>
    <key>SCA_GH_REPO</key><string>$GH_REPO_OVERRIDE</string>
    <key>SCA_CONCURRENT_RUNS</key><string>$RUNS</string>
  </dict>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/sca-issue-manager.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/sca-issue-manager.log</string>
</dict>
</plist>
EOF
}

unit() {
  cat <<EOF
[Unit]
Description=slack-cli-agent issue manager
StartLimitIntervalSec=0

[Service]
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONUNBUFFERED=1
Environment=SCA_HOST_ALIAS=$ALIAS
Environment=SCA_GH_REPO=$GH_REPO_OVERRIDE
Environment=SCA_CONCURRENT_RUNS=$RUNS
WorkingDirectory=$CO
ExecStart=$PYTHON $SCRIPT
Restart=always
RestartSec=30
# TERM goes to the daemon alone, which ends its child; leftovers are killed afterwards.
KillMode=mixed
# A child killed for memory must not take the daemon down with it; the daemon judges the run.
OOMPolicy=continue
TimeoutStopSec=180

[Install]
WantedBy=default.target
EOF
}

# Commit and push checks live in the tracked hooks, which git runs only through this setting.
if [ "$PRINT" = 0 ] && [ -z "$(git -C "$CO" config --local core.hooksPath)" ]; then
  git -C "$CO" config --local core.hooksPath .beads/hooks
fi

if [ "$PRINT" = 0 ] && ! [ -x "$PYTHON" ]; then
  echo "$PYTHON 이 없다. 이 체크아웃에서 uv sync 를 먼저 돌린다" >&2
  exit 1
fi

if [ "$(uname)" = "Darwin" ]; then
  if [ "$PRINT" = 1 ]; then plist; exit 0; fi
  mkdir -p "$(dirname "$PLIST")" "$HOME/Library/Logs"
  plist > "$PLIST"
  plutil -lint "$PLIST"
  launchctl bootout "gui/$(id -u)/local.sca-issue-manager" 2>/dev/null || true
  # bootout is asynchronous, and bootstrapping the same label too early fails.
  for _ in $(seq 1 900); do
    launchctl print "gui/$(id -u)/local.sca-issue-manager" >/dev/null 2>&1 || break
    sleep 0.2
  done
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  echo "local.sca-issue-manager 등록 : 로그 $HOME/Library/Logs/sca-issue-manager.log"
else
  if [ "$PRINT" = 1 ]; then unit; exit 0; fi
  mkdir -p "$(dirname "$UNIT")"
  unit > "$UNIT"
  systemctl --user daemon-reload
  systemctl --user enable sca-issue-manager.service
  systemctl --user restart sca-issue-manager.service
  echo "sca-issue-manager.service 등록 : 로그 journalctl --user -u sca-issue-manager"
  echo "로그인하지 않아도 돌게 하려면 loginctl enable-linger 를 켠다"
fi
