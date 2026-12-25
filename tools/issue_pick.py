"""Which open issues the issue manager may take, in the order to try them."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from typing import Any

from issue_claim import HOST_PREFIX
from issue_prs import linked_issues
from owner_report import TRUSTED, WIP_LABEL

BLOCKED = "status:blocked"
PRIORITIES = ("P1", "P2")
_SCOPE_HEADING = re.compile(r"#+\s*예상 범위\s*:?\s*$")
_SCOPE_LINE = re.compile(r"예상 범위\s*:")
# The extension is ASCII so that a Korean particle glued to a path ends it.
_PATH = re.compile(r"[\w./-]+\.[A-Za-z]{1,5}(?![A-Za-z0-9_/])")


def names(issue: Mapping[str, Any]) -> set[str]:
    return {label["name"] for label in issue["labels"]}


def wip_count(issues: list[dict[str, Any]]) -> int:
    return sum(1 for i in issues if WIP_LABEL in names(i) and "epic" not in names(i))


def priority(issue: Mapping[str, Any]) -> int:
    found = names(issue)
    return next((rank for rank, label in enumerate(PRIORITIES) if label in found), len(PRIORITIES))


def candidates(
    issues: list[dict[str, Any]], waiting: set[int], revivable: Collection[int] = (),
) -> list[dict[str, Any]]:
    """Issues that may be claimed, in the order to try them. `revivable` are blocked only by failure count."""
    return _in_order([i for i in issues if WIP_LABEL not in names(i)], waiting, revivable)


def abandonable(issues: list[dict[str, Any]], waiting: set[int], own_host: str) -> list[dict[str, Any]]:
    """Issues another host holds, in the order to try taking them over.."""
    held = [
        i for i in issues
        if WIP_LABEL in names(i) and any(n.startswith(HOST_PREFIX) and n != own_host for n in names(i))
    ]
    return _in_order(held, waiting)


def _in_order(
    issues: list[dict[str, Any]], waiting: set[int], revivable: Collection[int] = (),
) -> list[dict[str, Any]]:
    workable = [
        i for i in issues
        if i["author_association"] in TRUSTED and "epic" not in names(i) and i["number"] not in waiting
        and (BLOCKED not in names(i) or i["number"] in revivable)
    ]
    return sorted(workable, key=lambda i: (priority(i), i["created_at"], i["number"]))


def scope_files(body: str | None) -> set[str]:
    """Files named in the scope section of an issue body; empty when there is none to read."""
    found: set[str] = set()
    under_heading = in_paragraph = False
    for line in (body or "").splitlines():
        text = line.strip()
        if text.startswith("#"):
            under_heading, in_paragraph = bool(_SCOPE_HEADING.match(text)), False
        elif _SCOPE_LINE.match(text):
            in_paragraph = True
        elif not text:
            in_paragraph = False
        if under_heading or in_paragraph:
            found |= {path.removeprefix("./") for path in _PATH.findall(text)}
    return found


def _same_file(scoped: str, other: str) -> bool:
    """A scope may leave out the leading directories, but a bare name stands for the root file only."""
    if scoped == other:
        return True
    short, long = sorted((scoped, other), key=len)
    return "/" in short and long.endswith(f"/{short}")


def overlaps(
    issue: Mapping[str, Any], issues: list[dict[str, Any]], prs: list[dict[str, Any]], files: Mapping[int, set[str]],
) -> dict[str, list[str]]:
    """Work in progress that changes files in this issue's scope, as a label naming it to those files."""
    number, scope = issue["number"], scope_files(issue["body"])
    rivals = {
        f"이슈 #{i['number']}": scope_files(i["body"]) for i in issues
        if i["number"] != number and WIP_LABEL in names(i) and "epic" not in names(i)
        and i["author_association"] in TRUSTED
    }
    # Outsiders must not be able to push an issue back.
    rivals |= {
        f"PR #{p['number']}": files.get(p["number"], set()) for p in prs
        if not p["isCrossRepository"] and number not in linked_issues(p)
    }
    shared = {who: sorted(s for s in scope if any(_same_file(s, o) for o in theirs)) for who, theirs in rivals.items()}
    return {who: paths for who, paths in shared.items() if paths}


def overlap_note(found: Mapping[str, list[str]]) -> str:
    lines = [f"- {who}: {', '.join(f'`{path}`' for path in paths)}" for who, paths in found.items()]
    return "\n".join(["## 같은 파일을 고치는 겹치는 작업", "", *lines])
