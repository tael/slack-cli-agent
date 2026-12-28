#!/usr/bin/env bash
# Fails unless every status check main requires is successful on a commit.
#
#     tools/require_checks.sh <commit>
#
# The required list comes from the branch protection rather than a copy here,
# so adding a check to protection also gates the deploy. guard-gate is the one
# exception: it judges a pull request and never runs on a commit of main.
set -uo pipefail

say() { printf '[checks] %s\n' "$*"; }
die() { say "$*"; exit 1; }

commit="${1:-}"
[ -n "$commit" ] || die "대상 커밋을 인자로 준다 : tools/require_checks.sh <commit>"
command -v gh >/dev/null 2>&1 || die "gh 를 찾지 못했다. 필수 체크를 확인할 수 없다"

required="$(gh api "repos/{owner}/{repo}/branches/main/protection" \
  -q '.required_status_checks.contexts[]')" \
  || die "main 보호 설정의 필수 체크 목록을 읽지 못했다"
required="$(printf '%s\n' "$required" | grep -vx 'guard-gate')"
[ -n "$required" ] || die "필수 체크 목록이 비어 있다. main 보호 설정을 확인한다"

# Other workflows add check runs to the same commit without limit, so an
# unfiltered page can miss a required one. A commit carries one check run per
# attempt, so the latest start decides.
bad=""
while IFS= read -r name; do
  [ -n "$name" ] || continue
  verdict="$(gh api "repos/{owner}/{repo}/commits/$commit/check-runs" \
    -X GET -f "check_name=$name" -f per_page=100 \
    -q '.check_runs | select(length > 0) | max_by(.started_at) | .conclusion // "pending"')" \
    || die "대상 커밋의 체크 결과를 읽지 못했다 : ${commit:0:7}"
  [ "$verdict" = "success" ] || bad="$bad $name=${verdict:-없음}"
done <<<"$required"
[ -z "$bad" ] || die "필수 체크가 통과하지 않았다 : ${commit:0:7} -$bad"

say "통과 : $(printf '%s' "$required" | tr '\n' ' ')"
