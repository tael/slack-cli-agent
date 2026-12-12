#!/usr/bin/env bash
# The remote half of scripts/deploy.sh. deploy.sh feeds this file to a shell on
# another host (ssh, pct exec) as `bash -s -- <command> <args>`, so it must not
# read anything from the machine deploy.sh runs on.
#
#     prepare <checkout> <target>        fetch and refuse what the local move refuses
#     move    <checkout> <target>        put the checkout on a local main at target
#     record  <target> <source> <dir>... write the deploy record, restart the supervisor
#     mark    <target> <dir>...          write the restart marker
#
# Arguments carry no spaces: ssh joins them into one command line that the
# remote shell splits again.
#     state   <dir>...                   print "<dir> <role> <pid> <head>" per role
set -uo pipefail

cmd="${1:-}"
shift || true
ROLES="worker ingress"

g() { git -C "$co" -c core.hooksPath=/dev/null "$@"; }

boot_head() {
  python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("head",""))' "$1" 2>/dev/null
}

case "$cmd" in
  prepare)
    co="$1"; target="$2"
    [ -d "$co/.git" ] || { echo "체크아웃이 없다 : $co"; exit 1; }
    dirty="$(g status --porcelain --untracked-files=no)" || { echo "상태를 읽지 못했다 : $co"; exit 1; }
    [ -z "$dirty" ] || { printf '%s\n' "$dirty"; echo "커밋하지 않은 변경이 있다 : $co"; exit 1; }
    g fetch --quiet --prune origin || echo "origin 조회에 실패했다. 받아 둔 객체로 간다"
    g rev-parse --verify --quiet "$target^{commit}" >/dev/null || { echo "대상 커밋이 없다 : $target"; exit 1; }
    stray="$(g log --format='%h %s' HEAD --not "$target" --remotes --tags)" || exit 1
    [ -z "$stray" ] || { printf '%s\n' "$stray"; echo "원격·태그에 없는 커밋이 있다 : $co"; exit 1; }
    ;;
  move)
    co="$1"; target="$2"
    g checkout --quiet -B main "$target" || exit 1
    g branch --unset-upstream main >/dev/null 2>&1 || true
    g rev-parse --short HEAD
    ;;
  record)
    target="$1"; source="$2"; shift 2
    for dir in "$@"; do
      printf '{"head": "%s", "source": "%s"}\n' "$target" "$source" > "$dir/deploy-target.json" || exit 1
      name="$(basename "$dir")"; name="${name#.}"
      # The supervisor does not reload its own code; restart it before the marker.
      "${SYSTEMCTL:-systemctl}" restart "local.$name.supervise.service" >/dev/null 2>&1 \
        || echo "$name 감독 재기동 요청이 거부됐다. 옛 감독이 이 요청을 처리한다"
    done
    ;;
  mark)
    target="$1"; shift
    for dir in "$@"; do
      printf '%s\n%s\n%s\n' "$(date +%s)" "unknown" "scripts/deploy.sh : ${target:0:7} 배포" \
        > "$dir/apply-request" || exit 1
    done
    ;;
  state)
    for dir in "$@"; do
      for role in $ROLES; do
        pid="$(cat "$dir/$role.pid" 2>/dev/null || echo none)"
        head="$(boot_head "$dir/$role.boot.json")"
        echo "$dir $role ${pid:-none} ${head:-none}"
      done
    done
    ;;
  *)
    echo "모르는 명령 : $cmd"; exit 2
    ;;
esac
