"""What the open pull requests say about the issues they work on."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from issue_host import BRANCH_PREFIX
from owner_report import GH_REPO, TRUSTED, Gh

# Auto merge takes seconds, so a PR still open this long after it could merge is held by something else.
STUCK_SEC = 15 * 60
REQUIRED_CHECK = "all-green"
# The review workflow's account; its association is NONE although its findings have to be answered.
REVIEW_BOT = "claude"
_LINKED = re.compile(r"\b(?:refs|closes|fixes|resolves)\s+#(\d+)", re.IGNORECASE)


def linked_issues(pr: Mapping[str, Any]) -> set[int]:
    """Issues a same-repository PR works on; a fork's PR cannot steer the manager."""
    if pr["isCrossRepository"]:
        return set()
    found = {int(n) for n in _LINKED.findall(pr["body"] or "")}
    branch = pr["headRefName"].removeprefix(BRANCH_PREFIX)
    if branch != pr["headRefName"] and branch.isdigit():
        found.add(int(branch))
    return found


def changed_files(gh: Gh) -> dict[int, set[str]]:
    """Files each open PR changes. Asked apart from the other fields, so that its failure costs only this."""
    cmd = ["pr", "list", "--repo", GH_REPO, "--state", "open", "--limit", "200", "--json", "number,files"]
    return {pr["number"]: {f["path"] for f in pr["files"] or []} for pr in json.loads(gh(cmd))}


def is_stuck(pr: Mapping[str, Any], now: float) -> bool:
    """Armed and passed for a while, yet still open."""
    gates = [c for c in pr["statusCheckRollup"] or [] if c.get("name") == REQUIRED_CHECK]
    if not pr["autoMergeRequest"] or not gates or any(c.get("conclusion") != "SUCCESS" for c in gates):
        return False
    ready = [c["completedAt"] for c in gates] + [pr["autoMergeRequest"]["enabledAt"]]
    return now - max(datetime.fromisoformat(stamp).timestamp() for stamp in ready) > STUCK_SEC


def failed_checks(pr: Mapping[str, Any]) -> list[dict[str, Any]]:
    bad = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}
    return [c for c in pr["statusCheckRollup"] or [] if c.get("conclusion") in bad or c.get("state") in bad]


def is_unarmed(pr: Mapping[str, Any]) -> bool:
    """Ready for review, yet nothing will merge it."""
    return not pr["isDraft"] and not pr["autoMergeRequest"]


def arm(gh: Gh, pr: Mapping[str, Any]) -> None:
    """Sets auto merge. GitHub merges at once when everything has passed already."""
    cmd = ["pr", "merge", str(pr["number"]), "--repo", GH_REPO, "--auto", "--rebase"]
    gh([*cmd, "--match-head-commit", pr["headRefOid"]])


def is_waiting(pr: Mapping[str, Any], now: float) -> bool:
    """Set to merge by itself with nothing left to do, so there is nothing to do until it does."""
    return (
        bool(pr["autoMergeRequest"])
        and pr["mergeable"] != "CONFLICTING"
        and not failed_checks(pr)
        and not pr.get("unresolved")
        and not is_stuck(pr, now)
    )


def waiting_issues(prs: list[dict[str, Any]], now: float) -> set[int]:
    return {number for pr in prs if is_waiting(pr, now) for number in linked_issues(pr)}


def thread_text(thread: Mapping[str, Any]) -> str:
    """One review thread for the context file, without the words of outside authors."""
    lines = [f"### 대화 {thread['id']} ({thread['path']}:{thread['line'] or '-'})"]
    for comment in thread["comments"]["nodes"]:
        author = comment["author"] or {}
        bot = author.get("__typename") == "Bot" and author.get("login") == REVIEW_BOT
        trusted = bot or comment["authorAssociation"] in TRUSTED
        lines.append(comment["body"] if trusted else "(외부 작성자의 글은 싣지 않는다)")
    return "\n\n".join(lines)


def pr_progress(number: int, prs: list[dict[str, Any]]) -> list[Any]:
    """What moves on the open PRs of this issue. `mergeable` is left out: it changes whenever main does."""
    return sorted(
        [p["number"], p["headRefOid"], sorted(json.dumps(c, sort_keys=True) for c in p["statusCheckRollup"] or [])]
        for p in prs if number in linked_issues(p)
    )


def pr_notes(number: int, prs: list[dict[str, Any]], now: float) -> list[str]:
    """Why the open PRs of this issue will not merge by themselves."""
    notes = []
    for pr in prs:
        if number not in linked_issues(pr):
            continue
        if pr["unresolved"]:
            threads = "\n\n".join(thread_text(t) for t in pr["unresolved"])
            notes.append(f"## PR #{pr['number']} 의 해결되지 않은 리뷰 대화\n\n{threads}")
        elif is_stuck(pr, now):
            notes.append(
                f"## PR #{pr['number']} 는 자동 머지와 {REQUIRED_CHECK} 이 갖춰졌는데 머지되지 않았다\n\n"
                "원인을 확인해 머지되게 한다",
            )
    return notes

THREADS_QUERY = """query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100) { nodes { number reviewThreads(first: 100) { nodes {
      id isResolved path line comments(first: 20) { nodes { author { login __typename } authorAssociation body } }
    } } } }
  }
}"""
