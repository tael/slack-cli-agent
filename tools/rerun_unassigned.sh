#!/usr/bin/env bash
# Re-runs the cancelled jobs of a tests run when GitHub never assigned them a runner.
#
#     tools/rerun_unassigned.sh <run id>
#
# A cancelled job is re-run only when its annotations carry the hosted runner
# message. The concurrency group also cancels jobs, and re-running a superseded
# pull request run would cancel the newer run of the same group.
set -euo pipefail

NO_RUNNER='not acquired by Runner'
SUPERSEDED='higher priority waiting request'
MAX_ATTEMPTS=3

say() { printf '[rerun] %s\n' "$*"; }

run_id="${1:?run id}"
run="$(gh api "repos/{owner}/{repo}/actions/runs/$run_id")"
attempt="$(jq -er '.run_attempt' <<<"$run")"
conclusion="$(jq -er '.conclusion' <<<"$run")"
event="$(jq -er '.event' <<<"$run")"

if [ "$conclusion" != cancelled ] && [ "$conclusion" != failure ]; then
  say "run $run_id 결론이 $conclusion 이라 다시 돌리지 않는다"
  exit 0
fi
if [ "$attempt" -ge "$MAX_ATTEMPTS" ]; then
  say "run $run_id 가 이미 $attempt 번째 시도라 다시 돌리지 않는다"
  # Distinguish runner starvation from other cancellations and actual test failures.
  jobs_final="$(gh api "repos/{owner}/{repo}/actions/runs/$run_id/jobs?per_page=100")"
  unassigned_list=()
  other_cancelled_list=()
  while IFS=$'\t' read -r jid jname; do
    [ -z "$jid" ] && continue
    msgs="$(gh api "repos/{owner}/{repo}/check-runs/$jid/annotations" | jq -er '[.[].message] | join("\n")')"
    if grep -qF "$NO_RUNNER" <<<"$msgs"; then
      unassigned_list+=("$jname")
    else
      other_cancelled_list+=("$jname")
    fi
  done < <(jq -r '.jobs[] | select(.conclusion == "cancelled") | "\(.id)\t\(.name)"' <<<"$jobs_final")
  unassigned="$(IFS=', '; echo "${unassigned_list[*]:-}")"
  other_cancelled="$(IFS=', '; echo "${other_cancelled_list[*]:-}")"
  failed="$(jq -er '[.jobs[] | select(.conclusion == "failure")] | map(.name) | join(", ")' <<<"$jobs_final")"
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    {
      echo "### 취소 잡 원인 구분 (run $run_id, attempt $attempt)"
      echo "- 러너 미배정(코드 결함 아님): ${unassigned:-없음}"
      echo "- 기타 취소(새 run 대체·수동 취소 등): ${other_cancelled:-없음}"
      echo "- 실제 테스트 실패: ${failed:-없음}"
    } >> "$GITHUB_STEP_SUMMARY"
  fi
  if [ -n "$unassigned" ] && [ -z "$failed" ]; then
    printf '::warning title=러너 미배정 취소::%s 잡이 테스트 실패가 아닌 러너 미배정으로 취소됨 (run %s, 시도 %s)\n' "$unassigned" "$run_id" "$attempt"
  fi
  exit 0
fi

jobs="$(gh api "repos/{owner}/{repo}/actions/runs/$run_id/jobs?per_page=100")"
# A failed, timed out or otherwise unfinished job stays for its author; --failed would rerun it too.
other="$(jq -er '[.jobs[] | select(.conclusion != "success" and .conclusion != "cancelled" and .conclusion != "skipped")] | length' <<<"$jobs")"
if [ "$other" -gt 0 ]; then
  say "run $run_id 에 성공·취소 말고 다른 결론의 잡이 있어 다시 돌리지 않는다"
  exit 0
fi

cancelled_ids="$(jq -er '[.jobs[] | select(.conclusion == "cancelled") | .id] | map(tostring) | join(" ")' <<<"$jobs")"
if [ -z "$cancelled_ids" ]; then
  say "run $run_id 에 취소된 잡이 없어 다시 돌리지 않는다"
  exit 0
fi
# Every cancelled job must be a runner starvation; a superseded or manually
# cancelled job next to it means the run is not wanted any more.
for job_id in $cancelled_ids; do
  messages="$(gh api "repos/{owner}/{repo}/check-runs/$job_id/annotations" | jq -er '[.[].message] | join("\n")')"
  if grep -qF "$SUPERSEDED" <<<"$messages"; then
    say "잡 $job_id 은 새 run 에 밀려 취소됐다. 다시 돌리지 않는다"
    exit 0
  fi
  if ! grep -qF "$NO_RUNNER" <<<"$messages"; then
    say "잡 $job_id 은 러너 미할당이 아닌 이유로 취소됐다. 다시 돌리지 않는다"
    exit 0
  fi
done

if [ "$event" = pull_request ]; then
  workflow_id="$(jq -er '.workflow_id' <<<"$run")"
  branch="$(jq -er '.head_branch | @uri' <<<"$run")"
  latest="$(gh api "repos/{owner}/{repo}/actions/workflows/$workflow_id/runs?branch=$branch&event=pull_request&per_page=1" \
    | jq -er '.workflow_runs[0].id')"
  if [ "$latest" != "$run_id" ]; then
    say "브랜치에 더 새 run $latest 이 있어 run $run_id 을 다시 돌리지 않는다"
    exit 0
  fi
fi

say "run $run_id 의 잡이 러너를 못 받아 취소됐다. 취소된 잡을 다시 돌린다 (시도 $attempt)"
gh run rerun "$run_id" --failed
