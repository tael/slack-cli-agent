"""Per-model token and cost totals. The audit row's per-model table is cumulative
per session, so each row's usage is its difference from the previous row.
"""

from __future__ import annotations

from typing import Any

import pytest

from slack_cli_agent.observability.model_cost import merge_backfills, rollup, row_spends


def row(at: float, session: str, table: dict[str, tuple[int, float | None]], *,
       kind: str = "request", channel: str = "C1", run_output: int | None = None) -> dict[str, Any]:
    record: dict[str, Any] = {
        "at": at, "kind": kind, "channel": channel, "session_id": session,
        "model_usage": {
            model: {"input_tokens": 0, "output_tokens": out, "cache_creation_tokens": 0,
                    "cache_read_tokens": 0, **({"cost_usd": cost} if cost is not None else {})}
            for model, (out, cost) in table.items()
        },
    }
    if run_output is not None:
        record["usage"] = {"output_tokens": run_output, "unavailable": []}
    return record


def _day(epoch: float) -> str:
    return "2026-11-07"


class TestSessionCumulativeValueDifference:
    def test_taken_over_session_drops_previous_row(self) -> None:
        spends = row_spends([
            row(1, "s", {"sonnet": (4573, 0.92)}),
            row(2, "s", {"sonnet": (6000, 1.2), "opus": (8775, 2.2)}),
        ])
        assert spends[0].by_model["sonnet"]["output_tokens"] == 4573
        assert spends[1].by_model["sonnet"]["output_tokens"] == 1427
        assert spends[1].by_model["sonnet"]["cost_usd"] == pytest.approx(0.28)
        assert spends[1].by_model["opus"]["output_tokens"] == 8775

    def test_total_equals_the_last_cumulative_value(self) -> None:
        records = [row(i, "s", {"sonnet": (100 * i, 0.1 * i), "opus": (50 * i, 0.3 * i)})
                   for i in range(1, 6)]
        result = rollup(row_spends(records), 0, _day)
        by = {m["model"]: m for m in result["by_model"]}
        assert by["sonnet"]["output_tokens"] == 500
        assert by["opus"]["cost_usd"] == pytest.approx(1.5)
        assert result["cost_total_usd"] == pytest.approx(2.0)

    def test_a_decreased_value_counts_as_a_fresh_count(self) -> None:
        spends = row_spends([row(1, "s", {"m": (900, 0.9)}), row(2, "s", {"m": (100, 0.1)})])
        assert spends[1].by_model["m"]["output_tokens"] == 100

    def test_a_difference_smaller_than_this_run_output_is_not_cumulative(self) -> None:
        """When the CLI failed to restore session counters, using the difference undercounts."""
        spends = row_spends([
            row(1, "s", {"m": (1000, 1.0)}),
            row(2, "s", {"m": (1200, 1.2)}, run_output=1200),
        ])
        assert spends[1].by_model["m"]["output_tokens"] == 1200

    def test_different_session_counts_separately(self) -> None:
        spends = row_spends([row(1, "a", {"m": (10, 0.1)}), row(2, "b", {"m": (20, 0.2)})])
        assert [s.by_model["m"]["output_tokens"] for s in spends] == [10, 20]


class TestWindowAndCost:
    def test_rows_outside_the_window_are_used_only_for_subtraction(self) -> None:
        records = [row(1, "s", {"m": (100, 1.0)}), row(10, "s", {"m": (150, 1.5)})]
        result = rollup(row_spends(records), 5, _day)
        assert result["by_model"][0]["output_tokens"] == 50
        assert result["cost_total_usd"] == pytest.approx(0.5)
        assert result["sample"] == 1

    def test_total_is_none_if_cost_absent(self) -> None:
        result = rollup(row_spends([row(1, "s", {"m": (10, None)})]), 0, _day)
        assert result["cost_total_usd"] is None
        assert result["by_model"][0]["cost_usd"] is None
        assert result["by_model"][0]["output_tokens"] == 10

    def test_cost_by_category_and_channel(self) -> None:
        records = [
            row(1, "a", {"sonnet": (10, 0.1)}, channel="C1"),
            row(2, "b", {"opus": (10, 0.4)}, kind="review", channel="TS"),
        ]
        result = rollup(row_spends(records), 0, _day)
        assert result["cost_by_kind"] == {"request": 0.1, "review": 0.4}
        assert result["cost_by_channel"][0] == {"channel": "TS", "usd": 0.4}
        assert result["cost_median_usd"] == pytest.approx(0.1)
        assert [m["model"] for m in result["by_model"]] == ["opus", "sonnet"]


def test_groups_by_the_session_key_in_the_table_when_present() -> None:
    a = row(1, "row-a", {"m": (100, 1.0)})
    b = row(2, "row-b", {"m": (150, 1.5)})
    a["model_usage_session"] = b["model_usage_session"] = "eng"
    spends = row_spends([a, b])
    assert spends[1].by_model["m"]["output_tokens"] == 50


def _request(cost_row: str, **extra: Any) -> dict[str, Any]:
    table = {"m": {"input_tokens": 1, "output_tokens": 1, "cache_creation_tokens": 0, "cache_read_tokens": 0}}
    return {
        "at": 1.0, "kind": "request", "channel": "C", "session_id": "s", "interactive_prompt_id": "p",
        "interactive_cost_row": cost_row, "model_usage": table, **extra,
    }


def _backfill(**extra: Any) -> dict[str, Any]:
    table = {"m": {"input_tokens": 5, "output_tokens": 5, "cache_creation_tokens": 0, "cache_read_tokens": 0,
                   "cost_usd": 0.25}}
    return {"session_id": "s", "prompt_id": "p", "found": True, "model_usage": table, **extra}


def test_backfill_gives_a_pending_request_row_its_cost() -> None:
    (merged,) = merge_backfills([_request("pending")], [_backfill()])
    (spend,) = row_spends([merged])
    assert spend.cost_usd == 0.25


def test_backfill_leaves_rows_that_had_their_cost_or_name_another_turn() -> None:
    rendered = _request("render")
    other = _request("pending", interactive_prompt_id="q")
    assert merge_backfills([rendered, other], [_backfill()]) == [rendered, other]


def test_backfill_that_found_nothing_changes_nothing() -> None:
    pending = _request("pending")
    assert merge_backfills([pending], [{"session_id": "s", "prompt_id": "p", "found": False}]) == [pending]
