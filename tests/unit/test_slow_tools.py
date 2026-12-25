from __future__ import annotations

from typing import Any

from slack_cli_agent.observability.slow_tools import slow_turn_observation, tool_totals


def _use(ts: float, call_id: str, name: str) -> tuple[float, dict[str, Any]]:
    block = {"type": "tool_use", "id": call_id, "name": name, "input": {"command": "secret-token"}}
    return ts, {"message": {"content": [block]}}


def _result(ts: float, call_id: str, error: bool = False) -> tuple[float, dict[str, Any]]:
    block = {"type": "tool_result", "tool_use_id": call_id, "is_error": error, "content": "secret-body"}
    return ts, {"message": {"content": [block]}}


def _lines() -> list[tuple[float, dict[str, Any]]]:
    lines = [_use(0, "a", "Bash"), _result(100, "a"), _use(100, "b", "Bash"), _result(180, "b")]
    lines += [_use(180, "c", "mcp_snippet"), _result(190, "c", True)]
    lines += [_use(190, "d", "mcp_snippet"), _result(200, "d", True)]
    lines += [_use(200, "e", "Read"), _result(201, "e"), _use(201, "f", "Grep"), _result(203, "f")]
    lines += [_use(203, "g", "Glob"), _result(204, "g")]
    return lines


def test_totals_sum_time_calls_and_failures() -> None:
    totals = {total.name: total for total in tool_totals(_lines())}
    assert (totals["Bash"].sec, totals["Bash"].calls, totals["Bash"].failures) == (180, 2, 0)
    assert (totals["mcp_snippet"].sec, totals["mcp_snippet"].failures) == (20, 2)


def test_slow_turn_lists_top_three_without_inputs() -> None:
    text = slow_turn_observation(_lines(), 329)
    assert text == "Bash 180s(2회) / mcp_snippet 20s(2회, 실패 2회) / Grep 2s(1회)"
    assert "secret" not in text


def test_turn_at_or_under_threshold_has_no_line() -> None:
    assert slow_turn_observation(_lines(), 300) == ""
