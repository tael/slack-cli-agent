"""Which open issues the issue manager may take, in the order to try them."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from issue_claim import HOST_PREFIX
from owner_report import TRUSTED, WIP_LABEL

BLOCKED = "status:blocked"
PRIORITIES = ("P1", "P2")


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
