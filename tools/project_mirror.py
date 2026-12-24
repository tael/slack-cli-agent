#!/usr/bin/env python3
"""Mirror issue labels onto the Status column of the GitHub Projects board linked to the repository.

    tools/project_mirror.py [--dry-run] [--gh-repo OWNER/NAME]

Called by agent_bus_issue_bridge.py. One way only: labels and the closed state decide the column, and a card
moved by hand goes back on the next run. The board is the linked project whose Status has every column below,
so no project ID is committed. A repository without a linked project is skipped.

Open issues and closed `backlog` issues are added to the board. Other closed issues are moved, never added.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

from owner_report import GH_REPO, WIP_LABEL, Gh, gh_command, labels

BACKLOG, IN_PROGRESS, BLOCKED, DONE = COLUMNS = ("Backlog", "In Progress", "Blocked", "Done")
BACKLOG_LABEL = "backlog"

_ISSUE = """nodes {
  id number state stateReason labels(first: 30) { nodes { name } }
  projectItems(first: 20) { nodes { id project { id }
    status: fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } } } }
}"""
# Recently updated issues catch label changes and closings; the oldest open ones catch what was never added.
_QUERY = f"""query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{
  projectsV2(first: 20) {{ nodes {{ id closed
    status: field(name: "Status") {{ ... on ProjectV2SingleSelectField {{ id options {{ id name }} }} }} }} }}
  recent: issues(first: 50, orderBy: {{field: UPDATED_AT, direction: DESC}}) {{ {_ISSUE} }}
  open: issues(first: 50, states: OPEN, orderBy: {{field: CREATED_AT, direction: ASC}}) {{ {_ISSUE} }}
}} }}"""
_ADD = """mutation($project: ID!, $issue: ID!) {
  addProjectV2ItemById(input: {projectId: $project, contentId: $issue}) { item { id } } }"""
_MOVE = """mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item, fieldId: $field,
    value: {singleSelectOptionId: $option}}) { projectV2Item { id } } }"""


def graphql(gh: Gh, query: str, **variables: str) -> dict[str, Any]:
    fields = [arg for key, value in variables.items() for arg in ("-f", f"{key}={value}")]
    data: dict[str, Any] = json.loads(gh(["api", "graphql", "-f", f"query={query}", *fields]))["data"]
    return data


def column(issue: dict[str, Any]) -> str:
    names = labels(issue)
    if issue["state"] == "CLOSED":
        return BACKLOG if BACKLOG_LABEL in names and issue["stateReason"] != "COMPLETED" else DONE
    if "status:blocked" in names:
        return BLOCKED
    return IN_PROGRESS if WIP_LABEL in names else BACKLOG


def find_board(projects: list[dict[str, Any]]) -> tuple[str, str, dict[str, str]] | None:
    """Project ID, Status field ID and option IDs by column."""
    live = [p for p in projects if not p["closed"]]
    for project in live:
        status = project["status"] or {}
        options = {o["name"]: o["id"] for o in status.get("options", [])}
        if all(name in options for name in COLUMNS):
            return project["id"], status["id"], options
    if live:
        raise ValueError(f"Status 에 {', '.join(COLUMNS)} 가 모두 있는 보드가 없다")
    return None


def mirror(gh: Gh, repo: str, *, dry_run: bool = False) -> list[str]:
    owner, name = repo.split("/", 1)
    data = graphql(gh, _QUERY, owner=owner, name=name)["repository"]
    board = find_board(data["projectsV2"]["nodes"])
    if board is None:
        return []
    project, field, options = board
    issues = {i["number"]: i for i in [*data["open"]["nodes"], *data["recent"]["nodes"]]}
    log: list[str] = []
    for number, issue in sorted(issues.items()):
        target = column(issue)
        item = next((i for i in issue["projectItems"]["nodes"] if i["project"]["id"] == project), None)
        if item is None and target == DONE:
            continue
        current = ((item or {}).get("status") or {}).get("name")
        if current == target:
            continue
        if not dry_run:
            item_id = item["id"] if item else graphql(
                gh, _ADD, project=project, issue=issue["id"],
            )["addProjectV2ItemById"]["item"]["id"]
            graphql(gh, _MOVE, project=project, item=item_id, field=field, option=options[target])
        log.append(f"[{'예행' if dry_run else '보드'}] #{number} {current or '없음'} → {target}")
    return log


def report(repo: str = GH_REPO, *, dry_run: bool = False) -> int:
    try:
        lines = mirror(gh_command, repo, dry_run=dry_run)
    except subprocess.CalledProcessError as exc:
        print(f"보드 반영 실패: 종료 코드 {exc.returncode} {str(exc.stderr).strip()[-300:]}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired) as exc:
        detail = "명령 시간 초과" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        print(f"보드 반영 실패: {detail}", file=sys.stderr)
        return 1
    if lines:
        print("\n".join(lines))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--gh-repo", default=GH_REPO)
    args = ap.parse_args(argv)
    return report(args.gh_repo, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
