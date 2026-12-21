#!/usr/bin/env bash
# Labels a pull request "hot-file" when it touches a path in .github/hot-files.txt and
# lists the other open hot-file pull requests that touch the same paths.
# Never fails the caller: label and listing problems only print a warning.
set -u

: "${PR_NUMBER:?PR_NUMBER is required}"
: "${GH_REPO:?GH_REPO is required}"
LIST="${HOT_FILE_LIST:-.github/hot-files.txt}"
LABEL="hot-file"
SUMMARY="${GITHUB_STEP_SUMMARY:-/dev/stdout}"

hot_paths() {
    grep -v -e '^[[:space:]]*#' -e '^[[:space:]]*$' "$LIST"
}

changed_files() {
    gh api --paginate "repos/${GH_REPO}/pulls/$1/files" --jq '.[].filename'
}

hot_in() {
    grep -Fxf <(hot_paths) || true
}

set_label() {
    if [ -n "$1" ]; then
        gh label create "$LABEL" --color d93f0b --description "PR touches a frequently conflicting shared file" 2>/dev/null || true
        gh api -X POST "repos/${GH_REPO}/issues/${PR_NUMBER}/labels" -f "labels[]=${LABEL}" >/dev/null ||
            echo "경고: 라벨을 붙이지 못했습니다"
    else
        gh api -X DELETE "repos/${GH_REPO}/issues/${PR_NUMBER}/labels/${LABEL}" >/dev/null 2>&1 || true
    fi
}

mine="$(changed_files "$PR_NUMBER" | hot_in)"
set_label "$mine"

{
    echo "## hot-file 점검 (PR #${PR_NUMBER})"
    if [ -z "$mine" ]; then
        echo "핫 파일을 건드리지 않았습니다."
    else
        echo "이 PR 이 건드린 핫 파일:"
        echo "$mine" | while IFS= read -r path; do printf -- "- \`%s\`\n" "$path"; done
        echo
        echo "같은 파일을 건드리는 다른 열린 hot-file PR:"
        found=0
        for other in $(gh pr list --label "$LABEL" --state open --json number --jq '.[].number'); do
            [ "$other" = "$PR_NUMBER" ] && continue
            shared="$(changed_files "$other" | hot_in | grep -Fxf <(echo "$mine") || true)"
            [ -z "$shared" ] && continue
            found=1
            echo "- #${other}: $(echo "$shared" | paste -sd, -)"
        done
        if [ "$found" = 0 ]; then
            echo "- 없음"
        else
            echo
            echo "겹치는 PR 이 먼저 머지될 때까지 기다린 뒤 rebase 하십시오."
        fi
    fi
} >>"$SUMMARY" || true
exit 0
