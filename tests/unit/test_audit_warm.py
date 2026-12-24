"""The request audit row says whether the engine start took over an early process, and why not."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from pipeline_builders import build_pipeline, make_ctx, ok_response

from slack_cli_agent.core.audit_warm import warm_audit_fields


@pytest.mark.parametrize(("raw", "expected"), [
    ({}, {}),
    ({"warm": "yes"}, {}),
    ({"warm": {"hit": True, "miss": ""}}, {"warm_hit": True}),
    ({"warm": {"hit": False, "miss": "interactive"}}, {"warm_hit": False, "warm_miss_reason": "interactive"}),
    ({"warm": {"hit": False}}, {"warm_hit": False, "warm_miss_reason": "unknown"}),
])
def test_fields(raw: dict[str, Any], expected: dict[str, Any]) -> None:
    assert warm_audit_fields(raw) == expected


def test_the_request_row_carries_the_outcome() -> None:
    response = replace(ok_response(), raw={"warm": {"hit": False, "miss": "none_prepared"}})
    pipeline, deps = build_pipeline(responses=[response])

    pipeline.handle(make_ctx())

    row = deps["audit"].records[-1]
    assert row["warm_hit"] is False and row["warm_miss_reason"] == "none_prepared"


def test_a_response_the_runner_did_not_stamp_adds_no_key() -> None:
    pipeline, deps = build_pipeline(responses=[ok_response()])

    pipeline.handle(make_ctx())

    assert "warm_hit" not in deps["audit"].records[-1]
