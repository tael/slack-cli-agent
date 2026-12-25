#!/usr/bin/env python3
"""Wait for a PR of a claimed issue until it merges, needs work, or the time limit is reached.

    tools/issue_wait_pr.py ISSUE PR

Auto merge that is off is set again, except on a draft.
Exit 0: merged, or nothing left to do. Exit 1: there is something to do. Exit 2: could not tell.
Exit 3: stop, the issue is not yours.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import issue_claim
from issue_claim import GhFailed
from issue_prs import arm, failed_checks, is_stuck, is_unarmed, linked_issues, thread_text
from owner_report import GH_REPO, Gh

DONE, WORK_LEFT, UNKNOWN, STOP = 0, 1, issue_claim.UNKNOWN, issue_claim.STOP
POLL_SEC = 20
# With the calls of a last slow look, still short of the 10 minute cap on a claude tool call.
LIMIT_SEC = 8 * 60
CALL_SEC = 20
FIELDS = (
    "number,state,body,headRefName,headRefOid,isCrossRepository,isDraft,autoMergeRequest,mergeable,statusCheckRollup"
)
THREADS_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) { reviewThreads(first: 100) { nodes {
    id isResolved path line comments(first: 20) { nodes { author { login __typename } authorAssociation body } }
  } } } }
}"""


@dataclass(frozen=True)
class Clock:
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    epoch: Callable[[], float] = time.time


def quick_gh(cmd: list[str]) -> str:
    try:
        return subprocess.run(["gh", *cmd], capture_output=True, text=True, check=True, timeout=CALL_SEC).stdout
    except subprocess.CalledProcessError as exc:
        raise GhFailed(str(exc.stderr).strip()[-300:]) from None


def read_pr(gh: Gh, number: int) -> dict[str, Any]:
    pr: dict[str, Any] = json.loads(gh(["pr", "view", str(number), "--repo", GH_REPO, "--json", FIELDS]))
    if pr["state"] != "OPEN":
        return pr
    owner, name = GH_REPO.split("/")
    given = ["-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}"]
    reply = json.loads(gh(["api", "graphql", "-f", f"query={THREADS_QUERY}", *given]))
    threads = reply["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    return {**pr, "unresolved": [t for t in threads if not t["isResolved"]]}


def work_left(pr: Mapping[str, Any], now: float) -> list[str]:
    """What keeps the PR from merging and will not go away by waiting."""
    found = []
    if pr["unresolved"]:
        found.append("## 해결되지 않은 리뷰 대화\n\n" + "\n\n".join(thread_text(t) for t in pr["unresolved"]))
    if failed := failed_checks(pr):
        lines = [f"- {c.get('name') or c.get('context')} {c.get('detailsUrl') or c.get('targetUrl')}" for c in failed]
        found.append("## 실패한 검사\n\n" + "\n".join(lines))
    if pr["mergeable"] == "CONFLICTING":
        found.append("## 충돌\n\nmain 과 충돌한다. 충돌을 풀어 푸시한다")
    if pr["isDraft"]:
        found.append("## Draft\n\nDraft 라 자동 머지를 걸지 않았다")
    if is_stuck(pr, now):
        found.append("## 머지되지 않음\n\n자동 머지와 필수 검사가 갖춰졌는데 머지되지 않는다. 원인을 확인한다")
    return found


def look(gh: Gh, issue: int, number: int, env: Mapping[str, str], now: float) -> tuple[int, str] | None:
    """How the wait ends, or None to go on waiting."""
    pr = read_pr(gh, number)
    if pr["state"] == "MERGED":
        return DONE, f"PR #{number} 가 머지됐다"
    if pr["state"] != "OPEN":
        return WORK_LEFT, f"PR #{number} 가 머지되지 않고 닫혔다"
    if issue not in linked_issues(pr):
        return STOP, f"PR #{number} 는 이슈 #{issue} 의 PR 이 아니다"
    found = work_left(pr, now)
    if is_unarmed(pr):
        code = issue_claim.run(["check", str(issue)], gh, env)
        if code == STOP:
            return STOP, f"이슈 #{issue} 를 맡고 있지 않아 자동 머지를 걸지 않았다"
        if code != issue_claim.OK:
            raise GhFailed("이슈를 누가 맡는지 확인하지 못했다")
        try:
            arm(gh, pr)
            print(f"PR #{number} 에 자동 머지를 걸었다", flush=True)
        except (GhFailed, subprocess.TimeoutExpired) as exc:
            if not found:
                raise
            found.append(f"## 자동 머지\n\n걸지 못했다. 위 항목을 처리한 뒤 다시 실행한다: {exc}")
    return (WORK_LEFT, f"PR #{number} 에 할 일이 있다\n\n" + "\n\n".join(found)) if found else None


def wait(gh: Gh, issue: int, number: int, env: Mapping[str, str], clock: Clock) -> tuple[int, str]:
    deadline = clock.monotonic() + LIMIT_SEC
    while True:
        failure = ""
        try:
            if end := look(gh, issue, number, env, clock.epoch()):
                return end
        except (GhFailed, subprocess.TimeoutExpired, OSError, ValueError, KeyError, TypeError) as exc:
            failure = "명령 시간 초과" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        if clock.monotonic() + POLL_SEC > deadline:
            break
        clock.sleep(POLL_SEC)
    if failure:
        return UNKNOWN, f"PR #{number} 의 상태나 자동 머지 설정을 확인하지 못했다: {failure}"
    return DONE, f"PR #{number} 는 자동 머지가 걸려 있고 남은 일이 없다. 머지를 더 기다리지 않고 실행을 끝낸다"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("issue", type=int)
    parser.add_argument("pr", type=int)
    args = parser.parse_args(argv)
    code, text = wait(quick_gh, args.issue, args.pr, os.environ, Clock())
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
