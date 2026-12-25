#!/usr/bin/env bash
# Opens one issue for a failed main push run that re-running did not fix.
#
#     tools/open_main_failure_issue.sh <run id>
#
# The cause key hashes the failed job names and failed test ids. An open issue
# carrying the same key marker suppresses a new one, so repeated runs of the
# same failure open a single issue.
set -euo pipefail

AGGREGATE_JOB='all-green'

say() { printf '[main-failure] %s\n' "$*"; }

run_id="${1:?run id}"
run="$(gh api "repos/{owner}/{repo}/actions/runs/$run_id")"
jobs="$(gh api "repos/{owner}/{repo}/actions/runs/$run_id/jobs?per_page=100")"
url="$(jq -r '.html_url // empty' <<<"$run")"
sha="$(jq -r '.head_sha // empty' <<<"$run")"

failed_jobs="$(jq -r --arg agg "$AGGREGATE_JOB" '.jobs[] | select(.conclusion == "failure" and .name != $agg) | "\(.id)\t\(.name)"' <<<"$jobs")"
if [ -z "$failed_jobs" ]; then
  say "run $run_id 에 실패한 잡이 없어 이슈를 만들지 않는다"
  exit 0
fi

names=""
tests=""
while IFS=$'\t' read -r id name; do
  names+="$name"$'\n'
  log="$(gh api "repos/{owner}/{repo}/actions/jobs/$id/logs" 2>/dev/null || true)"
  tests+="$(grep -E '(^|[[:space:]])FAILED ' <<<"$log" | sed -E 's/.*FAILED ([^ ]+).*/\1/' || true)"$'\n'
done <<<"$failed_jobs"

key="$( { sort -u <<<"$names"; sort -u <<<"$tests"; } | sha1sum | cut -c1-12)"
marker="<!-- sca-main-failure: $key -->"

existing="$(gh issue list --state open --limit 200 --json number,body \
  | jq -r --arg m "$marker" '[.[] | select(.body | contains($m)) | .number] | first // empty')"
if [ -n "$existing" ]; then
  say "같은 원인의 열린 이슈 #$existing 이 있어 만들지 않는다"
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
