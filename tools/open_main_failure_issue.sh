#!/usr/bin/env bash
# Opens one issue for a failed main push run that re-running did not fix.
#
#     tools/open_main_failure_issue.sh <run id> [--unreadable <api path>]
#
# The cause key hashes the failed job names and failed test ids. An open issue
# carrying the same key marker suppresses a new one, so repeated runs of the
# same failure open a single issue.
# With --unreadable the caller could not read that path, so the cause is unknown:
# the issue is keyed by the run and states only what is known about it.
set -euo pipefail

# shellcheck source=tools/gh_read.sh
source "$(dirname "${BASH_SOURCE[0]}")/gh_read.sh"

AGGREGATE_JOB='all-green'

say() { printf '[main-failure] %s\n' "$*"; }

run_id="${1:?run id}"
unreadable=""
[ "${2:-}" != --unreadable ] || unreadable="${3:?api path}"
run_marker="<!-- sca-main-failure: run-$run_id -->"

# Prints the first open issue whose body satisfies the jq condition over $m and $run.
find_open_issue() {
  local issues
  issues="$(gh_read issue list --state open --limit 200 --json number,body)" || return 1
  jq -r --arg m "$2" --arg run "$run_id" "[.[] | select(.body | $1) | .number] | first // empty" <<<"$issues"
}

run="$(read_run "$run_id")"
url="$(jq -r '.html_url // empty' <<<"$run")"
sha="$(jq -r '.head_sha // empty' <<<"$run")"

if [ -n "$unreadable" ]; then
  # shellcheck disable=SC2016
  existing="$(find_open_issue 'contains("sca-main-failure:") and (contains($m) or test("/actions/runs/" + $run + "([^0-9]|$)"))' "$run_marker")"
  if [ -n "$existing" ]; then
    say "run $run_id 의 열린 이슈 #$existing 이 있어 만들지 않는다"
    exit 0
  fi
  body="$(cat <<BODY
$run_marker
main 의 tests run 이 실패했다. GitHub API 조회가 실패해 실패한 잡과 원인은 확인하지 못했다. 이 판정에서는 다시 돌리지 않았다.

- run: $url
- 커밋: ${sha:-알 수 없음}
- 조회하지 못한 경로: \`$unreadable\`

성공 기준(DoD):
- run 의 잡 목록과 로그에서 실패한 잡과 원인을 확인한다
- 러너 미배정이나 시간 예산 초과면 실패한 잡을 다시 돌리고, 그 밖의 원인이면 고친다
- main 의 tests run 이 성공한다
BODY
)"
  gh issue create --title "main CI 실패: run $run_id (실패한 잡 조회 불가)" --label P1 --label bug --body "$body"
  say "run $run_id 의 실패를 원인 미확인 이슈로 등록했다"
  exit 0
fi

jobs="$(gh_read api "repos/{owner}/{repo}/actions/runs/$run_id/jobs?per_page=100")"
failed_jobs="$(jq -r --arg agg "$AGGREGATE_JOB" '.jobs[] | select(.conclusion == "failure" and .name != $agg) | "\(.id)\t\(.name)"' <<<"$jobs")"
if [ -z "$failed_jobs" ]; then
  say "run $run_id 에 실패한 잡이 없어 이슈를 만들지 않는다"
  exit 0
fi

names=""
tests=""
while IFS=$'\t' read -r id name; do
  names+="$name"$'\n'
  log="$(gh_read api "repos/{owner}/{repo}/actions/jobs/$id/logs" || true)"
  tests+="$(grep -E '(^|[[:space:]])FAILED ' <<<"$log" | sed -E 's/.*FAILED ([^ ]+).*/\1/' || true)"$'\n'
done <<<"$failed_jobs"

key="$( { sort -u <<<"$names"; sort -u <<<"$tests"; } | shasum | cut -c1-12)"
marker="<!-- sca-main-failure: $key -->"

# shellcheck disable=SC2016
existing="$(find_open_issue 'contains($m) or contains("<!-- sca-main-failure: run-" + $run + " -->")' "$marker")"
if [ -n "$existing" ]; then
  say "같은 원인이나 같은 run 의 열린 이슈 #$existing 이 있어 만들지 않는다"
  exit 0
fi

job_list="$(sort -u <<<"$names" | sed '/^$/d' | paste -sd, - | sed 's/,/, /g')"
body="$(cat <<BODY
$marker
main 의 tests run 이 다시 돌려도 해결되지 않고 실패했다.

- run: $url
- 커밋: ${sha:-알 수 없음}
- 실패한 잡: $job_list

실패한 시험:
$(sort -u <<<"$tests" | sed '/^$/d; s/^/- /')

성공 기준(DoD):
- 위 실패의 원인이 코드·시험·설정 중 어디인지 밝혀 고친다
- main 의 tests run 이 성공한다
BODY
)"
gh issue create --title "main CI 실패: $job_list" --label P1 --label bug --body "$body"
say "run $run_id 의 실패를 이슈로 등록했다 (원인 키 $key)"
