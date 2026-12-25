#!/usr/bin/env bash
# Re-runs the cancelled jobs of a tests run when GitHub never assigned them a runner.
#
#     tools/rerun_unassigned.sh <run id>
#
# A cancelled job is re-run only when its annotations carry the hosted runner
# message. The concurrency group also cancels jobs, and re-running a superseded
# pull request run would cancel the newer run of the same group.
# A main push run whose only failures are tests over the time budget is re-run too.
set -euo pipefail

# shellcheck source=tools/gh_read.sh
source "$(dirname "${BASH_SOURCE[0]}")/gh_read.sh"

NO_RUNNER='not acquired by Runner'
SUPERSEDED='higher priority waiting request'
MAX_ATTEMPTS=3

BUDGET='over the .* budget for tests not marked slow'
AGGREGATE_JOB='all-green'

say() { printf '[rerun] %s\n' "$*"; }

# Opens the main failure issue when the run is a main push run with a failed job.
report_main_failure() {
  local branch default_branch
  branch="$(jq -r '.head_branch // empty' <<<"$run")"
  default_branch="$(jq -r '.repository.default_branch // "main"' <<<"$run")"
  [ "$event" = push ] && [ "$branch" = "$default_branch" ] || return 0
  "$(dirname "${BASH_SOURCE[0]}")/open_main_failure_issue.sh" "$run_id"
}

# Ends the script when a lookup it cannot decide without stayed unreadable. A failed
# main push run gets an issue, any other run ends as an error.
stop_unreadable() {
  local path="$1" branch default_branch
  branch="$(jq -r '.head_branch // empty' <<<"$run")"
  default_branch="$(jq -r '.repository.default_branch // "main"' <<<"$run")"
  if [ "$event" = push ] && [ "$branch" = "$default_branch" ] && [ "$conclusion" = failure ]; then
    # exec keeps the exit status; set -e is off inside a function called after ||.
    exec "$(dirname "${BASH_SOURCE[0]}")/open_main_failure_issue.sh" "$run_id" --unreadable "$path"
  fi
  say "$path 를 조회하지 못해 run $run_id 을 판정하지 못했다"
  exit 1
}

# True when every failed job of a main push run failed only on the time budget.
# Any other failed assertion, collection error or non-failure conclusion disqualifies it.
time_budget_only() {
  local jobs="$1" run="$2" branch default_branch ids id name log failed over
  branch="$(jq -er '.head_branch' <<<"$run")"
  default_branch="$(jq -r '.repository.default_branch // "main"' <<<"$run")"
  [ "$event" = push ] && [ "$branch" = "$default_branch" ] || return 1
  [ "$(jq -er '[.jobs[] | select(.conclusion != "success" and .conclusion != "skipped" and .conclusion != "failure")] | length' <<<"$jobs")" -eq 0 ] || return 1
  ids="$(jq -r --arg agg "$AGGREGATE_JOB" '.jobs[] | select(.conclusion == "failure" and .name != $agg) | .id' <<<"$jobs")"
  [ -n "$ids" ] || return 1
  for id in $ids; do
    log="$(gh_read api "repos/{owner}/{repo}/actions/jobs/$id/logs" || true)"
    failed="$(grep -cE '(^|[[:space:]])FAILED ' <<<"$log" || true)"
    over="$(grep -E '(^|[[:space:]])FAILED ' <<<"$log" | grep -c "$BUDGET" || true)"
    [ "$failed" -gt 0 ] && [ "$failed" -eq "$over" ] || return 1
    if grep -qE '(^|[[:space:]])ERROR |[0-9]+ errors?[ ,]|Traceback' <<<"$log"; then return 1; fi
    name="$(jq -r --argjson id "$id" '.jobs[] | select(.id == $id) | .name' <<<"$jobs")"
    say "잡 $name 의 실패 $failed 건이 모두 시간 예산 초과다"
  done
}

run_id="${1:?run id}"
jobs_path="repos/{owner}/{repo}/actions/runs/$run_id/jobs?per_page=100"
run="$(read_run "$run_id")"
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
  jobs_final="$(gh_read api "$jobs_path")" || stop_unreadable "$jobs_path"
  unassigned_list=()
  other_cancelled_list=()
  unreadable_list=()
  while IFS=$'\t' read -r jid jname; do
    [ -z "$jid" ] && continue
    if ! annotations="$(gh_read api "repos/{owner}/{repo}/check-runs/$jid/annotations")"; then
      unreadable_list+=("$jname")
      continue
    fi
    msgs="$(jq -er '[.[].message] | join("\n")' <<<"$annotations")"
    if grep -qF "$NO_RUNNER" <<<"$msgs"; then
      unassigned_list+=("$jname")
    else
      other_cancelled_list+=("$jname")
    fi
  done < <(jq -r '.jobs[] | select(.conclusion == "cancelled") | "\(.id)\t\(.name)"' <<<"$jobs_final")
  unassigned="$(IFS=', '; echo "${unassigned_list[*]:-}")"
  other_cancelled="$(IFS=', '; echo "${other_cancelled_list[*]:-}")"
  unreadable="$(IFS=', '; echo "${unreadable_list[*]:-}")"
  failed="$(jq -er '[.jobs[] | select(.conclusion == "failure")] | map(.name) | join(", ")' <<<"$jobs_final")"
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    {
      echo "### 취소 잡 원인 구분 (run $run_id, attempt $attempt)"
      echo "- 러너 미배정(코드 결함 아님): ${unassigned:-없음}"
      echo "- 기타 취소(새 run 대체·수동 취소 등): ${other_cancelled:-없음}"
      [ -z "$unreadable" ] || echo "- 취소 원인을 조회하지 못함: $unreadable"
      echo "- 실제 테스트 실패: ${failed:-없음}"
    } >> "$GITHUB_STEP_SUMMARY"
  fi
  if [ -n "$unassigned" ] && [ -z "$failed" ]; then
    printf '::warning title=러너 미배정 취소::%s 잡이 테스트 실패가 아닌 러너 미배정으로 취소됨 (run %s, 시도 %s)\n' "$unassigned" "$run_id" "$attempt"
  fi
  report_main_failure
  exit 0
fi

jobs="$(gh_read api "$jobs_path")" || stop_unreadable "$jobs_path"
# A failed, timed out or otherwise unfinished job stays for its author; --failed would rerun it too.
other="$(jq -er '[.jobs[] | select(.conclusion != "success" and .conclusion != "cancelled" and .conclusion != "skipped")] | length' <<<"$jobs")"
if [ "$other" -gt 0 ]; then
  if time_budget_only "$jobs" "$run"; then
    say "run $run_id 의 실패가 모두 시간 예산 초과라 실패한 잡을 다시 돌린다 (시도 $attempt)"
    gh run rerun "$run_id" --failed
    exit 0
  fi
  say "run $run_id 에 성공·취소 말고 다른 결론의 잡이 있어 다시 돌리지 않는다"
  report_main_failure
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
  annotations_path="repos/{owner}/{repo}/check-runs/$job_id/annotations"
  annotations="$(gh_read api "$annotations_path")" || stop_unreadable "$annotations_path"
  messages="$(jq -er '[.[].message] | join("\n")' <<<"$annotations")"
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
  latest="$(gh_read api "repos/{owner}/{repo}/actions/workflows/$workflow_id/runs?branch=$branch&event=pull_request&per_page=1" \
    | jq -er '.workflow_runs[0].id')"
  if [ "$latest" != "$run_id" ]; then
    say "브랜치에 더 새 run $latest 이 있어 run $run_id 을 다시 돌리지 않는다"
    exit 0
  fi
fi

say "run $run_id 의 잡이 러너를 못 받아 취소됐다. 취소된 잡을 다시 돌린다 (시도 $attempt)"
gh run rerun "$run_id" --failed
