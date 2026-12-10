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
  exit 0
fi

jobs="$(gh api "repos/{owner}/{repo}/actions/runs/$run_id/jobs?per_page=100")"
# A run with a real failure stays red for its author; --failed would rerun it too.
failed="$(jq -er '[.jobs[] | select(.conclusion == "failure")] | length' <<<"$jobs")"
if [ "$failed" -gt 0 ]; then
  say "run $run_id 에 실패한 잡이 있어 다시 돌리지 않는다"
  exit 0
fi

starved=0
for job_id in $(jq -er '.jobs[] | select(.conclusion == "cancelled") | .id' <<<"$jobs"); do
  messages="$(gh api "repos/{owner}/{repo}/check-runs/$job_id/annotations" | jq -er '[.[].message] | join("\n")')"
  if grep -qF "$SUPERSEDED" <<<"$messages"; then
    say "잡 $job_id 은 새 run 에 밀려 취소됐다. 다시 돌리지 않는다"
    exit 0
  fi
  if grep -qF "$NO_RUNNER" <<<"$messages"; then
    starved=1
  fi
done
if [ "$starved" -eq 0 ]; then
  say "run $run_id 에 러너를 못 받은 잡이 없어 다시 돌리지 않는다"
  exit 0
fi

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
