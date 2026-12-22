"""PreToolUse agent_schema_guard: investigator calls need target, stop_condition and output_format."""

from __future__ import annotations

import json
from typing import Any

import pytest

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import agent_schema_guard

FULL = {"target": "channels.json", "stop_condition": "찾으면 멈춘다", "output_format": "값 한 줄"}


def _check(subagent: str, tool_input: dict[str, Any], **data: Any) -> hookkit.GuardResult | None:
    payload = {
        "tool_name": "Agent",
        "tool_input": {"subagent_type": subagent, "prompt": "조사", **tool_input},
        **data,
    }
    return agent_schema_guard.check(hookkit.Call(payload, {}))


@pytest.mark.parametrize("worker", ["probe", "analyst", "lookup"])
def test_call_with_all_fields_passes(worker: str) -> None:
    assert _check(worker, FULL) is None


@pytest.mark.parametrize("missing", agent_schema_guard.REQUIRED_FIELDS)
def test_call_missing_a_field_is_denied_on_the_first_call(missing: str) -> None:
    result = _check("probe", {k: v for k, v in FULL.items() if k != missing})
    assert result is not None and result.deny.startswith(agent_schema_guard.MARKER)
    assert result.match == missing
    payload = json.loads(result.deny[result.deny.index("{") :])
    assert payload["missing"] == [missing] and payload["error"] == "missing_required_fields"


def test_blank_values_count_as_missing() -> None:
    result = _check("probe", {**FULL, "target": "  "})
    assert result is not None and result.match == "target"


def test_labelled_prompt_lines_satisfy_the_fields() -> None:
    prompt = "target: a.py\nstop_condition: 찾으면 멈춘다\n- output_format: 한 줄"
    assert _check("probe", {"prompt": prompt}) is None


@pytest.mark.parametrize("worker", ["handoff", "coder", "planner"])
def test_other_workers_are_not_judged(worker: str) -> None:
    assert _check(worker, {}) is None


def test_subagent_and_non_agent_calls_are_not_judged() -> None:
    assert _check("probe", {}, agent_id="a1") is None
    assert _check("probe", {}, tool_name="Read") is None


def test_delegation_note_lists_guard_required_fields():
    from pathlib import Path

    import slack_cli_agent
    from slack_cli_agent.guard.pretool import agent_schema_guard as g

    note = (Path(slack_cli_agent.__file__).parent / "assets/prompts/flow_delegation_note.md").read_text("utf-8")
    assert g.LABEL_EXAMPLE in note
    assert all(f"{f}:" in note for f in g.REQUIRED_FIELDS)
    assert g.LABEL_EXAMPLE in g.reason(["target"])
