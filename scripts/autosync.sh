#!/usr/bin/env bash
# Keeps the checkout this script lives in on origin/main, so a merge reaches
# every bot installed from it without anyone running a deploy.
#
#     scripts/autosync.sh            one pass; launchd or a systemd timer runs it every 5 minutes
#
# Each pass compares state and acts on the difference, so a pass that missed
# something is made up by the next one:
#   1. origin/main moved and its required checks passed -> record the target in
#      every bot's deploy-target.json, then fast-forward the checkout. While
#      origin/main's checks are pending or failed, the newest commit between
#      the checkout and origin/main whose checks passed is the target. The bots'
#      supervisors restart each bot once it is idle (supervisor_auto_apply).
#   2. a bot still runs another commit long after the move and no restart is
#      pending -> write its restart marker, the same one scripts/deploy.sh writes.
#   3. every bot runs the checkout's commit -> restart each supervisor once for
#      that commit; a supervisor does not reload its own code. A failed restart is
#      not recorded, so the next pass retries it.
#
# A pinned rollback (scripts/deploy.sh --to writes source "rollback"; a plain
# deploy.sh run clears it), a dirty or off-main checkout, a commit origin/main
# lacks, and failed checks stop step 1 and DM the owner once per reason. So does
# an old index.lock, unless it is empty and no process holds it: then it is moved
# to the state directory and step 1 goes on.
set -uo pipefail

CO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE="${AUTOSYNC_STATE_DIR:-$HOME/.local/state/sca-autosync}"
# Longer than the supervisor's idle wait plus its review deferral, so the marker
# is the fallback and not the usual path.
STALE_SEC="${AUTOSYNC_STALE_SEC:-3600}"
LAUNCHCTL="${LAUNCHCTL:-/bin/launchctl}"
SYSTEMCTL="${SYSTEMCTL:-systemctl}"
CHECKS_API="${AUTOSYNC_CHECKS_API:-https://api.github.com/repos/tael/slack-cli-agent}"
# Without gh the protection settings are unreadable, so the name is fixed here.
FIXED_CHECK="all-green"
ROLES="worker ingress"
LOCK_STALE_SEC="${AUTOSYNC_LOCK_STALE_SEC:-600}"
# macOS keeps lsof in /usr/sbin, which a minimal PATH leaves out.
LSOF="${LSOF:-$(PATH="$PATH:/usr/sbin" command -v lsof)}"
# How many commits below origin/main one pass inspects for a passed one.
GREEN_SCAN_MAX="${AUTOSYNC_SCAN_MAX:-30}"
mkdir -p "$STATE"

say() { printf '%s [autosync] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }
g() { git -C "$CO" -c core.hooksPath=/dev/null "$@"; }

field() {
  python3 -c 'import json,sys
try: print(json.load(open(sys.argv[1])).get(sys.argv[2], ""))
except Exception: print("")' "$1" "$2"
}

install_root_of() {
  local python="$1/venv/bin/python"
  [ -x "$python" ] || return 1
  "$python" - <<'PY' 2>/dev/null
import pathlib
import slack_cli_agent
print(pathlib.Path(slack_cli_agent.__file__).resolve().parents[2])
PY
}

name_of() { local n; n="$(basename "$1")"; printf '%s' "${n#.}"; }

# A bot whose supervisor is not registered never restarts, and a venv that is
# not a bot (the console) has no boot record; both would hold the pass forever.
supervised() {
  if [ "$(uname)" = "Darwin" ]; then
    "$LAUNCHCTL" print "gui/$(id -u)/local.$1.supervisor" >/dev/null 2>&1
  else
    "$SYSTEMCTL" is-enabled --quiet "local.$1.supervise.service" >/dev/null 2>&1
  fi
}

# A booted bot without a supervisor stays on its old commit with no error anywhere,
# so the owner hears about it once per bot.
report_unsupervised() {
  local dir="$1" name
  name="$(name_of "$dir")"
  [ -f "$dir/worker.boot.json" ] || return 0
  [ -e "$STATE/unsupervised-$name" ] && return 0
  local reason="$name 감독이 등록되지 않아 자동 반영에서 빠진다. 등록은 tools/register-launchd.sh $name supervisor"
  say "$reason"
  if "$dir/venv/bin/python" "$CO/tools/notify-owner.py" "$name" \
    "자동 반영($(hostname -s)) : $reason" >/dev/null 2>&1; then
    : > "$STATE/unsupervised-$name"
  else
    say "소유자 알림 실패. 다음 회차에 다시 보낸다"
  fi
}

# A host that runs only the issue manager has no bot, yet its daemon restarts
# only when the checkout's HEAD moves. The service file names the checkout it runs.
issue_manager_registered() {
  local unit="$HOME/.config/systemd/user/sca-issue-manager.service"
  [ "$(uname)" = "Darwin" ] && unit="$HOME/Library/LaunchAgents/local.sca-issue-manager.plist"
  [ -f "$unit" ] && grep -qF "$CO/tools/issue_manager.py" "$unit"
}

bots=()
for dir in "$HOME"/.*/; do
  dir="${dir%/}"
  [ -x "$dir/venv/bin/python" ] || continue
  [ "$(install_root_of "$dir")" = "$CO" ] || continue
  if ! supervised "$(name_of "$dir")"; then
    report_unsupervised "$dir"
    continue
  fi
  bots+=("$dir")
done
[ "${#bots[@]}" -gt 0 ] || issue_manager_registered || exit 0

notify() {
  local reason="$1"
  say "$reason"
  [ "$(cat "$STATE/last-notice" 2>/dev/null)" = "$reason" ] && return 0
  printf '%s' "$reason" > "$STATE/last-notice"
  [ "${#bots[@]}" -gt 0 ] || return 0
  "${bots[0]}/venv/bin/python" "$CO/tools/notify-owner.py" "$(name_of "${bots[0]}")" \
    "자동 반영($(hostname -s)) : $reason" >/dev/null 2>&1 || say "소유자 알림 실패"
}

# Prints success, pending or failed for the required checks of a commit.
checks_of() {
  local commit="$1"
  if [ -n "${AUTOSYNC_CHECKS_CMD:-}" ]; then
    $AUTOSYNC_CHECKS_CMD "$commit"
    return
  fi
  if command -v gh >/dev/null 2>&1; then
    local out
    out="$(cd "$CO" && bash tools/require_checks.sh "$commit" 2>&1)" && { echo success; return; }
    # A required check with no run yet (a just-merged commit) counts as pending, as in the curl path.
    case "$out" in *pending* | *=없음*) echo pending ;; *) echo failed ;; esac
    return
  fi
  curl -fsS -G "$CHECKS_API/commits/$commit/check-runs" \
    --data-urlencode "check_name=$FIXED_CHECK" -d per_page=100 2>/dev/null | python3 -c '
import json, sys
try:
    runs = json.load(sys.stdin)["check_runs"]
except Exception:
    print("pending"); sys.exit()
latest = max(runs, key=lambda r: r["started_at"], default={})
verdict = latest.get("conclusion")
print("success" if verdict == "success" else "pending" if verdict is None else "failed")'
}

# Newest commit after $1 up to and excluding $2 whose required checks passed;
# empty when none did. Commits whose checks are pending or failed are skipped.
latest_green_between() {
  local commit
  while IFS= read -r commit; do
    [ "$(checks_of "$commit")" = "success" ] && { printf '%s' "$commit"; return 0; }
  done < <(g rev-list --max-count="$GREEN_SCAN_MAX" "$1..$2" | tail -n +2)
  return 0
}

# GNU stat rejects -f %m and BSD stat rejects -c.
mtime_of() { stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null; }

# lsof exits 1 both for "no holder" and for an error; only an error prints a message.
lock_holder() {
  local out
  [ -n "$LSOF" ] || { echo unknown; return; }
  out="$("$LSOF" -w -t -- "$1" 2>&1)"
  case "$out" in
    "") echo none ;;
    *[!0-9[:space:]]*) echo unknown ;;
    *) printf "%s" "$out" | tr "\n" " " ;;
  esac
}

# Returns 0 when nothing blocks the index, 2 for a recent lock that a running git
# may still release, and 1 for an old lock that was left in place.
clear_index_lock() {
  local lock created holder detail
  lock="$(g rev-parse --path-format=absolute --git-path index.lock)"
  created="$(mtime_of "$lock")" || return 0
  if [ $(( $(date +%s) - created )) -lt "$LOCK_STALE_SEC" ]; then
    say "다른 git 작업의 index.lock 이 있다. 다음 회차에 다시 본다"
    return 2
  fi
  holder="$(lock_holder "$lock")"
  detail="생성 $(TZ=Asia/Seoul date -r "$lock" '+%Y-%m-%d %H:%M:%S') KST"
  case "$holder" in
    none) detail="$detail, 보유 프로세스 없음" ;;
    unknown) detail="$detail, 보유 프로세스 확인 못 함" ;;
    *) detail="$detail, 보유 프로세스 있음(PID ${holder% })" ;;
  esac
  # The time is read again so that a lock taken since the first look is not moved.
  if [ "$holder" = none ] && [ ! -s "$lock" ] && [ "$(mtime_of "$lock")" = "$created" ] \
    && mv -f "$lock" "$STATE/index.lock.$created"; then
    notify "멈춘 git 이 남긴 빈 index.lock 을 옮기고 반영을 계속한다 : $detail"
    return 0
  fi
  notify "index.lock 이 남아 있어 반영하지 않는다 : $detail, $(wc -c < "$lock" | tr -d ' ')바이트"
  return 1
}

move_checkout() {
  local head want
  g fetch --quiet origin main || { say "origin 조회 실패. 다음 회차에 다시 본다"; return 0; }
  head="$(g rev-parse HEAD)"; want="$(g rev-parse origin/main)"
  [ "$head" != "$want" ] || return 0
  local dir
  for dir in ${bots[@]+"${bots[@]}"}; do
    if [ "$(field "$dir/deploy-target.json" source)" = "rollback" ]; then
      notify "롤백 고정 중이라 ${want:0:7} 을 반영하지 않는다 ($(name_of "$dir")). 해제는 scripts/deploy.sh"
      return 0
    fi
  done
  [ "$(g rev-parse --abbrev-ref HEAD)" = "main" ] \
    || { notify "운영 체크아웃이 main 이 아니라 반영하지 않는다 : $CO"; return 1; }
  [ -z "$(g --no-optional-locks status --porcelain --untracked-files=no)" ] \
    || { notify "운영 체크아웃에 커밋하지 않은 변경이 있어 반영하지 않는다 : $CO"; return 1; }
  g merge-base --is-ancestor HEAD "$want" \
    || { notify "운영 체크아웃에 origin/main 에 없는 커밋이 있어 반영하지 않는다 : $(g log --format=%h HEAD --not "$want" | tr '\n' ' ')"; return 1; }
  local verdict target
  verdict="$(checks_of "$want")"
  target="$want"
  if [ "$verdict" != "success" ]; then
    target="$(latest_green_between "$head" "$want")"
    if [ -z "$target" ]; then
      case "$verdict" in
        pending) say "${want:0:7} 필수 체크 진행 중. 다음 회차에 다시 본다"; return 0 ;;
        *) notify "${want:0:7} 필수 체크가 통과하지 않아 반영하지 않는다"; return 1 ;;
      esac
    fi
    say "${want:0:7} 필수 체크가 끝나지 않아 통과한 ${target:0:7} 까지만 반영한다"
    want="$target"
  fi
  clear_index_lock
  case $? in 0) ;; 2) return 0 ;; *) return 1 ;; esac
  # The record comes first: the supervisor compares the restart it makes with it.
  for dir in ${bots[@]+"${bots[@]}"}; do
    printf '{"head": "%s", "source": "origin/main"}\n' "$want" > "$dir/deploy-target.json"
  done
  g merge --ff-only --quiet "$want" || { notify "fast-forward 실패 : ${head:0:7} -> ${want:0:7}"; return 1; }
  g branch --unset-upstream main >/dev/null 2>&1 || true
  date +%s > "$STATE/moved-at"
  say "${head:0:7} -> ${want:0:7}"
  if [ -d "$CO/.venv" ]; then
    # The existing interpreter is named so that a .python-version change never
    # rebuilds the venv under running bots; switching interpreters is manual.
    (cd "$CO" && "$(command -v uv || echo "$HOME/.local/bin/uv")" sync --frozen --extra dev --python "$CO/.venv/bin/python" >/dev/null 2>&1) \
      || say "uv sync 실패"
  fi
  rm -f "$STATE/last-notice"
}

marker_pending() { [ -e "$1/apply-request" ] || [ -e "$1/apply-running" ]; }

restart_supervisor() {
  if [ "$(uname)" = "Darwin" ]; then
    "$LAUNCHCTL" kickstart -k "gui/$(id -u)/local.$1.supervisor" >/dev/null 2>&1
  else
    "$SYSTEMCTL" restart "local.$1.supervise.service" >/dev/null 2>&1
  fi
}

move_checkout
status=$?

head="$(g rev-parse HEAD)"
[ -f "$STATE/moved-at" ] || date +%s > "$STATE/moved-at"
moved_at="$(cat "$STATE/moved-at")"
late=""
for dir in ${bots[@]+"${bots[@]}"}; do
  behind=""
  for role in $ROLES; do
    [ "$(field "$dir/$role.boot.json" head)" = "$head" ] || behind=1
  done
  [ -n "$behind" ] || continue
  late="$late $(name_of "$dir")"
  if ! marker_pending "$dir" && [ $(( $(date +%s) - moved_at )) -ge "$STALE_SEC" ]; then
    printf '%s\n%s\n%s\n' "$(date +%s)" "unknown" "scripts/autosync.sh : ${head:0:7} 반영" > "$dir/apply-request"
    say "$(name_of "$dir") 가 ${head:0:7} 로 뜨지 않아 재기동 마커를 썼다"
  fi
done

if [ -z "$late" ]; then
  for dir in ${bots[@]+"${bots[@]}"}; do
    marker_pending "$dir" && continue
    name="$(name_of "$dir")"
    [ "$(cat "$STATE/supervisor-$name" 2>/dev/null)" = "$head" ] && continue
    restart_supervisor "$name" || { say "$name 감독 재기동 실패. 다음 회차에 다시 시도한다"; continue; }
    echo "$head" > "$STATE/supervisor-$name"
    say "$name 감독을 ${head:0:7} 로 재기동했다"
  done
fi
exit "$status"
