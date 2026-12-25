# shellcheck shell=bash
# Sourced by the main CI recovery scripts. GitHub lookups that outlast a transient error.
#
# Lookups only: a write that reports 404 or 5xx may have gone through, so
# repeating it could run it twice.

GH_READ_DELAYS=(15 30 60 120 240)
# Seconds since the script started after which no further wait begins.
GH_READ_BUDGET=600

# Runs gh with the given arguments and prints its output, retrying on 404 and 5xx.
gh_read() {
  local out err_file message delay try=1 tries=$((${#GH_READ_DELAYS[@]} + 1)) target="$*"
  err_file="$(mktemp)"
  while true; do
    if out="$(gh "$@" 2>"$err_file")"; then
      rm -f "$err_file"
      printf '%s\n' "$out"
      return 0
    fi
    message="$(tr '\n' ' ' <"$err_file")"
    printf '[gh] 조회 실패 (%s/%s) %s: %s\n' "$try" "$tries" "$target" "$message" >&2
    grep -qE 'HTTP (404|5[0-9]{2})' <<<"$message" || break
    [ "$try" -lt "$tries" ] || break
    delay="${GH_READ_DELAYS[$((try - 1))]}"
    [ $((SECONDS + delay)) -le "$GH_READ_BUDGET" ] || break
    sleep "$delay"
    try=$((try + 1))
  done
  rm -f "$err_file"
  return 1
}

# Prints the run object. The workflow_run event that started the job carries the
# same object, so it stands in when the lookup fails.
read_run() {
  local id="$1"
  gh_read api "repos/{owner}/{repo}/actions/runs/$id" && return 0
  [ -n "${GITHUB_EVENT_PATH:-}" ] || return 1
  jq -e --argjson id "$id" '.workflow_run | select(.id == $id)' "$GITHUB_EVENT_PATH" || return 1
  printf '[gh] run %s 정보를 이벤트에서 읽었다\n' "$id" >&2
}
