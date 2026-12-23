#!/usr/bin/env bash
# Puts a development commit into service and carries the restart through.
#
#     scripts/deploy.sh              # deploy the development checkout's main
#     scripts/deploy.sh --to <sha>   # deploy that commit (rollback)
#
# The ops checkout is the tree the bot's virtualenv points at as an editable
# install. Cherry-picking or resetting it by hand produces commits whose
# content matches a dev commit under a different hash, and the restart check
# compares that tree with the process it started - so a tree nobody updated
# also reports a match. One script is the whole deploy path for that reason.
#
# The ops checkout sits on a local main with no upstream and the repo's hooks,
# so a commit made there is refused by the same pre-commit check as the dev
# main. Being on main also lets the restart supervisor restart a bot whose
# install moved. The move refuses to drop a commit no other ref reaches.
#
# Bots on other hosts are listed one per line in the remotes file
# (DEPLOY_REMOTES_FILE, default ~/.config/slack-cli-agent/deploy-remotes):
#
#     <command prefix that runs a shell there> | <checkout path> | <bot dir> ...
#     ssh -o BatchMode=yes proxmox pct exec 112 -- | /root/Jobs/slack-cli-agent-ops | /root/.rei /root/.asuka
#
# Each remote checkout gets the same checks, move, record, marker and boot
# confirmation as the local one, through scripts/deploy-remote.sh. Without
# that a remote bot stayed on whatever commit someone last pulled by hand.
#
# Run it detached (nohup) from inside a turn: the restart takes the worker
# down with that turn, and a process tied to the turn dies before the
# confirmation steps.
set -uo pipefail

DEV_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="${DEPLOY_STATE_DIR:-$HOME/.shinji}"
LAUNCH_PREFIX="${DEPLOY_LAUNCH_PREFIX:-local.shinji}"
LAUNCHCTL="${LAUNCHCTL:-/bin/launchctl}"
UV="${DEPLOY_UV:-uv}"
# The worker finishes in-flight work after TERM, so the PID swap arrives late.
CONFIRM_TIMEOUT_SEC="${DEPLOY_CONFIRM_TIMEOUT_SEC:-900}"
SUPERVISOR_SETTLE_SEC="${DEPLOY_SUPERVISOR_SETTLE_SEC:-15}"
ROLES=(worker ingress)
REMOTES_FILE="${DEPLOY_REMOTES_FILE:-$HOME/.config/slack-cli-agent/deploy-remotes}"
REMOTE_SCRIPT="$(dirname "${BASH_SOURCE[0]}")/deploy-remote.sh"
# Bare python3 is the homebrew one; this reads boot records only.
PY_BIN="${DEPLOY_PYTHON:-$STATE_DIR/venv/bin/python}"

step=0
say() { printf '[deploy] %s\n' "$*"; }
begin() { step=$((step + 1)); say "$step/6 $*"; }
die() { say "실패 : $step 단계에서 멈췄다 - $*"; exit 1; }

usage() {
  cat <<'TXT'
scripts/deploy.sh              개발 체크아웃 main 의 HEAD 를 운영에 배포한다
scripts/deploy.sh --to <sha>   그 커밋으로 배포한다 (롤백)
TXT
}

target_arg=""
while [ $# -gt 0 ]; do
  case "$1" in
    --to) target_arg="${2:-}"; shift 2 || die "--to 뒤에 커밋이 없다" ;;
    --to=*) target_arg="${1#--to=}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage; die "모르는 인자 : $1" ;;
  esac
done

install_root_of() {
  local python="$1/venv/bin/python"
  [ -x "$python" ] || return 1
  "$python" - <<'PY' 2>/dev/null
import pathlib
import slack_cli_agent
print(pathlib.Path(slack_cli_agent.__file__).resolve().parents[2])
PY
}

OPS_DIR="${DEPLOY_OPS_DIR:-$(install_root_of "$STATE_DIR")}"
[ -n "$OPS_DIR" ] && [ -d "$OPS_DIR/.git" ] || die "운영 체크아웃을 찾지 못했다 : '$OPS_DIR'"
[ "$OPS_DIR" != "$DEV_DIR" ] || die "운영 체크아웃과 개발 체크아웃이 같은 트리다 : $DEV_DIR"

r_prefix=(); r_checkout=(); r_bots=()
if [ -f "$REMOTES_FILE" ]; then
  trim() { printf '%s' "$1" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//'; }
  while IFS='|' read -r prefix checkout bots; do
    case "$(trim "$prefix")" in ''|\#*) continue ;; esac
    r_prefix+=("$(trim "$prefix")"); r_checkout+=("$(trim "$checkout")"); r_bots+=("$(trim "$bots")")
  done < "$REMOTES_FILE"
fi
[ "${#r_prefix[@]}" -eq 0 ] || [ -f "$REMOTE_SCRIPT" ] || die "원격 배포 스크립트가 없다 : $REMOTE_SCRIPT"

# remote <index> <command> <args>... runs deploy-remote.sh on that host.
remote() {
  local i="$1"; shift
  local -a prefix
  read -r -a prefix <<< "${r_prefix[$i]}"
  "${prefix[@]}" bash -s -- "$@" < "$REMOTE_SCRIPT"
}

# remote_state <index> prints "<dir> <role> <pid> <head>" for that host's bots.
remote_state() {
  local i="$1"; local -a bots
  read -r -a bots <<< "${r_bots[$i]}"
  remote "$i" state "${bots[@]}"
}

dev() { git -C "$DEV_DIR" "$@"; }
# The script's own git calls skip the hooks: reference-transaction would refuse
# to move main to a rollback target that only a tag or this checkout holds.
ops() { git -C "$OPS_DIR" -c core.hooksPath=/dev/null "$@"; }

begin "대상 커밋 확인"
branch="$(dev rev-parse --abbrev-ref HEAD)" || die "개발 브랜치를 읽지 못했다"
if [ -n "$target_arg" ]; then
  # A rollback target may exist only in the ops checkout.
  target="$(dev rev-parse --verify --quiet "$target_arg^{commit}" \
    || ops rev-parse --verify --quiet "$target_arg^{commit}")" \
    || die "그런 커밋이 두 체크아웃에 다 없다 : $target_arg"
else
  # main is the trunk, and the only branch the ops checkout takes.
  [ "$branch" = "main" ] || die "개발 트리가 main 이 아니다 : $branch. main 으로 switch 한 뒤 다시 돈다"
  target="$(dev rev-parse --verify main)" || die "개발 main 을 읽지 못했다"
fi
dirty="$(dev status --porcelain --untracked-files=no)" || die "개발 트리 상태를 읽지 못했다"
[ -z "$dirty" ] || {
  printf '%s\n' "$dirty" | sed 's/^/  /'
  die "개발 트리에 커밋하지 않은 변경이 있다. 커밋하거나 stash 한 뒤 다시 돈다"
}
ops rev-parse --verify HEAD >/dev/null || die "운영 HEAD 를 읽지 못했다"
ops_branch="$(ops rev-parse --abbrev-ref HEAD)" || die "운영 브랜치를 읽지 못했다"
ops_dirty="$(ops status --porcelain --untracked-files=no)" || die "운영 트리 상태를 읽지 못했다"
[ -z "$ops_dirty" ] || {
  printf '%s\n' "$ops_dirty" | sed 's/^/  /'
  die "운영 트리에 커밋하지 않은 변경이 있다. 덮어쓰기 전에 사람이 봐야 한다"
}
say "    대상 $(git -C "$DEV_DIR" rev-parse --short "$target" 2>/dev/null \
  || ops rev-parse --short "$target") / 개발 $branch / 운영 $ops_branch $(ops rev-parse --short HEAD)"

begin "트렁크 확인"
if [ -z "$target_arg" ]; then
  dev fetch --quiet origin main || die "origin/main 조회가 실패했다"
  # A commit that is not on origin/main is not deployable: the ops checkout
  # takes the trunk, and nothing else has been reviewed as the trunk. The
  # script does not push: main takes pull requests only, so a local commit
  # that is not there yet has not been through its checks.
  dev merge-base --is-ancestor "$target" origin/main \
    || die "대상이 origin/main 의 조상이 아니다 : ${target:0:7} - PR 로 머지한 뒤 배포한다"
  say "    origin/main : $(dev rev-parse --short origin/main)"
else
  # A rollback target lives in a tag or the ops checkout, not necessarily on
  # the trunk, so the trunk check is left to the no-argument path.
  say "    건너뜀 - 롤백 배포 (대상 ${target:0:7})"
fi

begin "필수 체크 확인"
if [ -n "$target_arg" ]; then
  # A rollback target has already been in service, and an old commit may have
  # no check runs left to read.
  say "    건너뜀 - 롤백 배포 (대상 ${target:0:7})"
else
  (cd "$DEV_DIR" && bash tools/require_checks.sh "$target") | sed 's/^/    /' \
    || die "대상 커밋의 필수 체크를 확인하지 못했다 : ${target:0:7}"
fi

begin "운영 체크아웃 이동"
ops fetch --quiet --prune origin || say "    origin 조회에 실패했다. 이미 받아 둔 객체로 간다"
ops rev-parse --verify --quiet "$target^{commit}" >/dev/null \
  || die "대상 커밋이 운영 체크아웃에 없다 : $target"
# A commit only the current branch reaches is lost by the move. One a remote
# branch or a tag reaches is kept there, which is also how to let this pass.
stray="$(ops log --format='%h %s' HEAD --not "$target" --remotes --tags)" \
  || die "운영에만 있는 커밋을 읽지 못했다"
if [ -n "$stray" ]; then
  printf '%s\n' "$stray" | sed 's/^/  /'
  die "운영 체크아웃에 main 에 없는 커밋이 있다. PR 로 main 에 넣거나 태그를 단 뒤 다시 돈다"
fi
# Remote checks run before the local move, so a refused remote leaves every
# host where it was.
for ((i = 0; i < ${#r_prefix[@]}; i++)); do
  out="$(remote "$i" prepare "${r_checkout[$i]}" "$target" 2>&1)" || {
    printf '%s\n' "$out" | sed 's/^/  /'
    die "원격 체크아웃을 옮길 수 없다 : ${r_prefix[$i]} ${r_checkout[$i]}"
  }
done
dropped="$(ops log --format='%h %s' HEAD --not "$target")"
[ -z "$dropped" ] || { say "    대상에 없는 커밋 (원격·태그에 남아 있다) :"; printf '%s\n' "$dropped" | sed 's/^/      /'; }
if ops merge-base --is-ancestor HEAD "$target"; then moved="fast-forward"; else moved="reset"; fi
ops checkout --quiet -B main "$target" || die "운영 체크아웃을 대상 커밋으로 옮기지 못했다"
ops branch --unset-upstream main >/dev/null 2>&1 || true
if [ "$ops_branch" != "main" ] && [ "$ops_branch" != "HEAD" ]; then
  ops branch -D "$ops_branch" >/dev/null || die "옛 운영 브랜치를 지우지 못했다 : $ops_branch"
  say "    옛 운영 브랜치 삭제 : $ops_branch"
fi
git -C "$OPS_DIR" config core.hooksPath .beads/hooks || die "운영 체크아웃에 훅을 걸지 못했다"
say "    $moved : main $(ops rev-parse --short HEAD)"
# The existing interpreter is named so that a .python-version change never
# rebuilds the venv under running bots; switching interpreters is manual.
keep_python=()
[ -x "$OPS_DIR/.venv/bin/python" ] && keep_python=(--python "$OPS_DIR/.venv/bin/python")
(cd "$OPS_DIR" && "$UV" sync --frozen --extra dev ${keep_python[@]+"${keep_python[@]}"} >/dev/null) || die "운영 가상환경을 맞추지 못했다"
for ((i = 0; i < ${#r_prefix[@]}; i++)); do
  moved_to="$(remote "$i" move "${r_checkout[$i]}" "$target" 2>&1)" \
    || die "원격 체크아웃을 옮기지 못했다 : ${r_prefix[$i]} ${r_checkout[$i]} - $moved_to"
  say "    원격 ${r_checkout[$i]} : main $moved_to"
done

begin "재기동 요청"
# Every running bot whose install is this checkout loads the new tree, so each
# gets the same record, supervisor restart and marker. A bot left out kept the
# code it booted with while its hook scripts already ran the new one.
bot_dirs=("$STATE_DIR"); bot_labels=("$LAUNCH_PREFIX")
for dir in "$HOME"/.*/; do
  dir="${dir%/}"
  [ "$dir" != "$STATE_DIR" ] || continue
  [ "$(install_root_of "$dir")" = "$OPS_DIR" ] || continue
  label="local.$(basename "$dir" | sed 's/^\.//')"
  # A bot whose launchd jobs are switched off would never swap its PID.
  "$LAUNCHCTL" print "gui/$(id -u)/$label.supervisor" >/dev/null 2>&1 || continue
  bot_dirs+=("$dir"); bot_labels+=("$label")
done
say "    대상 봇 : $(for d in "${bot_dirs[@]}"; do basename "$d"; done | tr '\n' ' ')"
source="origin/main"; [ -z "$target_arg" ] || source="rollback"
before=()
for b in "${!bot_dirs[@]}"; do
  dir="${bot_dirs[$b]}"
  printf '{"head": "%s", "source": "%s"}\n' "$target" "$source" \
    > "$dir/deploy-target.json" || die "배포 대상 기록을 쓰지 못했다 : $dir"
  for role in "${ROLES[@]}"; do
    before+=("$(cat "$dir/$role.pid" 2>/dev/null || echo none)")
  done
  # The supervisor is resident and does not replace its own code, so it is
  # restarted before the marker: otherwise this deploy's restart report comes
  # out of whatever code that process booted with.
  "$LAUNCHCTL" kickstart -k "gui/$(id -u)/${bot_labels[$b]}.supervisor" >/dev/null 2>&1 \
    || say "    $(basename "$dir") 감독 재기동 요청이 거부됐다. 옛 감독이 이 요청을 처리한다"
done
r_before=()
for ((i = 0; i < ${#r_prefix[@]}; i++)); do
  say "    원격 대상 봇 : ${r_bots[$i]}"
  state_now="$(remote_state "$i")" || die "원격 봇 상태를 읽지 못했다 : ${r_prefix[$i]}"
  r_before+=("$state_now")
  read -r -a rb <<< "${r_bots[$i]}"
  remote "$i" record "$target" "$source" "${rb[@]}" | sed 's/^/    /'
  [ "${PIPESTATUS[0]}" = 0 ] || die "원격 배포 대상 기록을 쓰지 못했다 : ${r_prefix[$i]}"
done
sleep "$SUPERVISOR_SETTLE_SEC"
for ((i = 0; i < ${#r_prefix[@]}; i++)); do
  read -r -a rb <<< "${r_bots[$i]}"
  remote "$i" mark "$target" "${rb[@]}" \
    || die "원격 재기동 마커를 쓰지 못했다 : ${r_prefix[$i]}"
done
# TURN_ID is the requesting turn's channel:ts. Only the bot that ran that turn
# can post into it; another bot's token gets channel_not_found there, so every
# other marker carries no requester and its supervisor reports to admin only.
requester_dir="${SCA_STATE_DIR:-$STATE_DIR}"; requester_dir="${requester_dir%/}"
for dir in "${bot_dirs[@]}"; do
  turn="unknown"
  [ "${dir%/}" != "$requester_dir" ] || turn="${TURN_ID:-unknown}"
  printf '%s\n%s\n%s\n' "$(date +%s)" "$turn" \
    "scripts/deploy.sh : ${target:0:7} 배포" \
    > "$dir/apply-request" || die "재기동 마커를 쓰지 못했다 : $dir"
done
say "    마커 작성. PID 교체를 기다린다 (최대 ${CONFIRM_TIMEOUT_SEC}초)"

begin "기동 확인"
deadline=$(( $(date +%s) + CONFIRM_TIMEOUT_SEC ))
while :; do
  swapped=1; i=0
  for dir in "${bot_dirs[@]}"; do
    for role in "${ROLES[@]}"; do
      now="$(cat "$dir/$role.pid" 2>/dev/null || echo none)"
      [ "$now" != "none" ] && [ "$now" != "${before[$i]}" ] || swapped=0
      i=$((i + 1))
    done
  done
  for ((i = 0; i < ${#r_prefix[@]}; i++)); do
    now="$(remote_state "$i")" || { swapped=0; continue; }
    # Rows line up with the ones read before the marker: same dirs, same roles.
    changed="$(paste -d' ' <(printf '%s\n' "${r_before[$i]}") <(printf '%s\n' "$now") \
      | awk '$3 == $7 || $7 == "none" { bad = 1 } END { print bad ? 0 : 1 }')"
    [ "$changed" = 1 ] || swapped=0
  done
  [ "$swapped" = 1 ] && break
  [ "$(date +%s)" -lt "$deadline" ] || die "PID 가 바뀌지 않았다. 재기동이 되지 않았다"
  sleep 3
done
bad=""
for dir in "${bot_dirs[@]}"; do
  for role in "${ROLES[@]}"; do
    head="$("$PY_BIN" -c 'import json,sys;print(json.load(open(sys.argv[1])).get("head",""))' \
      "$dir/$role.boot.json" 2>/dev/null)"
    [ "$head" = "$target" ] || bad="$bad $(basename "$dir")/$role=${head:-없음}"
    say "    $(basename "$dir") $role pid=$(cat "$dir/$role.pid" 2>/dev/null) head=${head:0:7}"
  done
done
for ((i = 0; i < ${#r_prefix[@]}; i++)); do
  while read -r dir role pid head; do
    [ "$head" = "$target" ] || bad="$bad $dir/$role=$head"
    say "    원격 $dir $role pid=$pid head=${head:0:7}"
  done < <(remote_state "$i")
done
[ -z "$bad" ] || die "기동 커밋이 대상과 다르다 : 기대 ${target:0:7}, 기동$bad"

say "배포 완료 : ${target:0:7} - 운영 main $(ops rev-parse --short HEAD)"
