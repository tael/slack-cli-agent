"""Router workflows branch onto existing paths only when the profile lists them."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.engine.tool_selection import ToolSelection
from slack_cli_agent.guard.lite import LITE_OPEN_ENV
from slack_cli_agent.routing.route_activation import (
    LITE,
    LITE_CHANGE,
    ROUTE_MAX_CHARS,
    ROUTE_PATHS,
    RouteActivation,
)
from slack_cli_agent.routing.workflow_router import BOT_MAINTENANCE, FOLLOWUP, PERSONAL_DEEP, WEB_LOOKUP

CHANGE_ENV = {"SCA_LITE_CHANGE_OPEN": "1"}


def _fields(workflow: str, matched: bool = True) -> dict[str, object]:
    return {"route_workflow_id": workflow, "route_matched": matched}


def test_nothing_branches_by_default() -> None:
    off = RouteActivation()
    for workflow in ROUTE_PATHS:
        assert off.path_for(_fields(workflow), "x") == ""
        assert off.env(_fields(workflow), "x", owner=True) == {}


def test_a_listed_workflow_opens_its_existing_path() -> None:
    on = RouteActivation.from_names([WEB_LOOKUP, BOT_MAINTENANCE], CHANGE_ENV)
    assert on.path_for(_fields(WEB_LOOKUP), "도쿄 날씨") == LITE
    assert on.env(_fields(WEB_LOOKUP), "도쿄 날씨", owner=False) == {LITE_OPEN_ENV: "1"}
    assert on.path_for(_fields(BOT_MAINTENANCE), "모델 변경") == LITE_CHANGE
    assert on.env(_fields(BOT_MAINTENANCE), "모델 변경", owner=True) == CHANGE_ENV


def test_the_change_path_is_for_owner_tiers_only() -> None:
    on = RouteActivation.from_names([BOT_MAINTENANCE], CHANGE_ENV)
    assert on.env(_fields(BOT_MAINTENANCE), "모델 변경", owner=False) == {}


@pytest.mark.parametrize("workflow", [PERSONAL_DEEP, "deep", "unknown"])
def test_unlisted_and_unknown_workflows_stay_on_the_default_path(workflow: str) -> None:
    on = RouteActivation.from_names([WEB_LOOKUP, "unknown"], CHANGE_ENV)
    assert on.workflows == {WEB_LOOKUP}
    assert on.path_for(_fields(workflow), "x") == ""


def test_an_unmatched_decision_never_branches() -> None:
    on = RouteActivation.from_names([WEB_LOOKUP])
    assert on.path_for(_fields(WEB_LOOKUP, matched=False), "x") == ""
    assert on.path_for({}, "x") == ""


def test_a_long_request_keeps_the_default_path() -> None:
    on = RouteActivation.from_names([WEB_LOOKUP])
    limit = ROUTE_MAX_CHARS[WEB_LOOKUP]
    assert on.path_for(_fields(WEB_LOOKUP), "가" * limit) == LITE
    assert on.path_for(_fields(WEB_LOOKUP), "가" * (limit + 1)) == ""


def test_followup_has_no_length_cap_of_its_own() -> None:
    on = RouteActivation.from_names([FOLLOWUP])
    assert on.path_for(_fields(FOLLOWUP), "가" * 500) == LITE


class TestPipelineBranch:
    _TOOLS = ToolSelection.allow(["Agent", "Read"])

    def _pipeline(self, tmp_path: Path, workflows: list[str]) -> tuple[Any, Any]:
        from test_pipeline import build_pipeline, ok_response

        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline._plan_gate_responses = 3
        pipeline._can_delegate = lambda _tools: True
        pipeline._route_activation = RouteActivation.from_names(workflows, CHANGE_ENV)
        return pipeline, deps

    def _env(self, pipeline: Any, text: str, tier: str = "owner") -> dict[str, str]:
        from test_pipeline import make_ctx

        return pipeline._plan_gate_env(tier, None, self._TOOLS, (make_ctx(text=text), False))

    def test_an_activated_lookup_opens_lite_for_that_turn_only(self, tmp_path: Path) -> None:
        pipeline, _ = self._pipeline(tmp_path, [WEB_LOOKUP])
        assert self._env(pipeline, "오늘 서울 날씨 알려줘")[LITE_OPEN_ENV] == "1"
        assert LITE_OPEN_ENV not in self._env(pipeline, "이 함수가 왜 느린지 설명해 줘")

    def test_nothing_is_added_when_the_profile_lists_no_workflow(self, tmp_path: Path) -> None:
        pipeline, _ = self._pipeline(tmp_path, [])
        assert LITE_OPEN_ENV not in self._env(pipeline, "오늘 서울 날씨 알려줘")

    def test_a_long_report_with_a_keyword_falls_back_to_the_default_path(self, tmp_path: Path) -> None:
        pipeline, _ = self._pipeline(tmp_path, [WEB_LOOKUP])
        assert LITE_OPEN_ENV not in self._env(pipeline, "시세 " + "가" * 200)

    def test_a_turn_without_the_plan_flow_gets_no_branch_env(self, tmp_path: Path) -> None:
        pipeline, _ = self._pipeline(tmp_path, [WEB_LOOKUP])
        pipeline._can_delegate = lambda _tools: False
        assert self._env(pipeline, "오늘 서울 날씨 알려줘") == {}

    def test_the_request_row_names_the_requested_branch(self, tmp_path: Path) -> None:
        from test_pipeline import make_ctx

        pipeline, deps = self._pipeline(tmp_path, [WEB_LOOKUP])
        pipeline.handle(make_ctx(text="오늘 서울 날씨 알려줘"))
        assert deps["audit"].records[0]["route_branch"] == LITE

    def test_the_row_has_no_branch_field_when_off(self, tmp_path: Path) -> None:
        from test_pipeline import make_ctx

        pipeline, deps = self._pipeline(tmp_path, [])
        pipeline.handle(make_ctx(text="오늘 서울 날씨 알려줘"))
        assert "route_branch" not in deps["audit"].records[0]
