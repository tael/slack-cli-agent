"""Which model a claude turn is recorded under when models beside the main one also ran."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_engine import SETTINGS, claude_profile

from slack_cli_agent.engine.claude import ClaudeEngine

MAIN = "claude-opus-5-6"
WORKER = "claude-sonnet-5-6"
TITLE = "claude-haiku-5-5"


def _assistant(model: Any, parent: str | None = None) -> dict[str, Any]:
    return {"type": "assistant", "parent_tool_use_id": parent,
            "message": {"model": model, "content": [{"type": "text", "text": "답"}]}}


def _result(**tokens: int) -> dict[str, Any]:
    names = {"main": MAIN, "worker": WORKER, "title": TITLE}
    return {"type": "result", "subtype": "success", "is_error": False, "session_id": "s", "result": "답",
            "modelUsage": {names[k]: {"outputTokens": v} for k, v in tokens.items()}}


def _recorded(tmp_path: Path, *events: dict[str, Any]) -> str | None:
    engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
    return engine.parse("\n".join(json.dumps(event) for event in events), "", 0).model_actual


def test_a_side_call_with_more_output_is_not_the_main_model(tmp_path: Path) -> None:
    assert _recorded(tmp_path, _assistant(MAIN), _result(main=167, title=242)) == MAIN


def test_a_worker_with_more_output_is_not_the_main_model(tmp_path: Path) -> None:
    events = [_assistant(MAIN), _assistant(WORKER, parent="toolu_1"), _result(main=3931, worker=9269)]
    assert _recorded(tmp_path, *events) == MAIN


def test_a_switch_inside_the_turn_records_the_model_that_answered(tmp_path: Path) -> None:
    assert _recorded(tmp_path, _assistant(WORKER), _assistant(MAIN), _result(main=5, worker=50)) == MAIN


@pytest.mark.parametrize("model", ["<synthetic>", "", None, 3])
def test_a_message_without_a_real_model_name_is_skipped(tmp_path: Path, model: object) -> None:
    assert _recorded(tmp_path, _assistant(MAIN), _assistant(model), _result(main=5, title=50)) == MAIN


def test_without_a_main_message_a_tie_stays_unknown(tmp_path: Path) -> None:
    assert _recorded(tmp_path, _assistant(WORKER, parent="toolu_1"), _result(main=5, worker=5)) is None
