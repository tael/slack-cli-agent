"""Labels decide the board column, and an unchanged issue causes no write."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import project_mirror as pm


def _issue(
    number: int, *names: str, state: str = "OPEN", reason: str | None = None, on_board: str | None = None,
) -> dict[str, Any]:
    item = {"id": f"item{number}", "project": {"id": "board"}, "status": {"name": on_board}}
    return {
        "id": f"issue{number}", "number": number, "state": state, "stateReason": reason,
        "labels": {"nodes": [{"name": n} for n in names]},
        "projectItems": {"nodes": [item] if on_board else []},
    }


def _project(*columns: str) -> dict[str, Any]:
    options = [{"id": f"opt-{c}", "name": c} for c in columns]
    return {"id": "board", "closed": False, "status": {"id": "status", "options": options}}


class FakeGh:
    def __init__(self, *issues: dict[str, Any], projects: tuple[dict[str, Any], ...] | None = None) -> None:
        self.issues = list(issues)
        self.projects = [_project(*pm.COLUMNS)] if projects is None else list(projects)
        self.added: list[str] = []
        self.moved: dict[str, str] = {}

    def __call__(self, cmd: list[str]) -> str:
        values = dict(arg.split("=", 1) for arg in cmd if "=" in arg)
        if "addProjectV2ItemById" in values["query"]:
            self.added.append(values["issue"])
            return json.dumps({"data": {"addProjectV2ItemById": {"item": {"id": f"new-{values['issue']}"}}}})
        if "updateProjectV2ItemFieldValue" in values["query"]:
            self.moved[values["item"]] = values["option"]
            return json.dumps({"data": {}})
        nodes = {"nodes": self.issues}
        repository = {"projectsV2": {"nodes": self.projects}, "recent": nodes, "open": nodes}
        return json.dumps({"data": {"repository": repository}})


@pytest.mark.parametrize(("issue", "expected"), [
    (_issue(1), "Backlog"),
    (_issue(1, "wip"), "In Progress"),
    (_issue(1, "wip", "status:blocked"), "Blocked"),
    (_issue(1, "backlog", state="CLOSED", reason="NOT_PLANNED"), "Backlog"),
    (_issue(1, "backlog", state="CLOSED", reason="COMPLETED"), "Done"),
    (_issue(1, "wip", state="CLOSED", reason="COMPLETED"), "Done"),
])
def test_labels_and_state_decide_the_column(issue: dict[str, Any], expected: str) -> None:
    assert pm.column(issue) == expected


def test_only_changed_issues_are_written() -> None:
    gh = FakeGh(
        _issue(1, "wip"),
        _issue(2, "wip", on_board="In Progress"),
        _issue(3, state="CLOSED", reason="COMPLETED", on_board="In Progress"),
        _issue(4, state="CLOSED", reason="COMPLETED"),
    )
    pm.mirror(gh, "o/r")
    assert gh.added == ["issue1"]
    assert gh.moved == {"new-issue1": "opt-In Progress", "item3": "opt-Done"}


def test_dry_run_writes_nothing() -> None:
    gh = FakeGh(_issue(1, "wip"))
    assert pm.mirror(gh, "o/r", dry_run=True)
    assert not gh.added and not gh.moved


def test_no_linked_board_is_skipped_but_missing_columns_are_an_error() -> None:
    assert pm.mirror(FakeGh(_issue(1), projects=()), "o/r") == []
    with pytest.raises(ValueError, match="Blocked"):
        pm.mirror(FakeGh(_issue(1), projects=(_project("Todo", "Done"),)), "o/r")
