"""The per-model rollup merges the cost table a background exit found after the reply."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_web_metrics import insert_incident, make_profile, open_db

from slack_cli_agent.observability.audit import REQUEST_KIND
from slack_cli_agent.web.metrics import MetricsCollector


def _table(sonnet: tuple[int, float], opus: tuple[int, float]) -> dict[str, object]:
    def row(out: int, cost: float) -> dict[str, object]:
        return {"input_tokens": 1, "output_tokens": out, "cache_creation_tokens": 0,
                "cache_read_tokens": 0, "cost_usd": cost}
    return {"claude-sonnet-5-5": row(*sonnet), "claude-opus-5-5": row(*opus)}


def test_cost_backfill_row_supplies_the_cost_of_a_pending_request(tmp_path: Path) -> None:
    profile = make_profile(tmp_path)
    db = open_db(profile)
    now = 1_800_000_000.0
    bare = {"claude-sonnet-5-5": {"input_tokens": 1, "output_tokens": 10, "cache_creation_tokens": 0,
                                  "cache_read_tokens": 0}}
    insert_incident(db, kind=REQUEST_KIND, at=now - 300, channel="C1", session_id="sid", model_usage=bare,
                    interactive_cost_row="pending", interactive_prompt_id="p1")
    insert_incident(db, kind="model_cost_backfill", at=now - 290, channel="", session_id="sid", prompt_id="p1",
                    found=True, model_usage=_table((10, 0.3), (0, 0.0)))
    db.close()

    usage = MetricsCollector(profile, now=lambda: now).collect(days=7)["usage"]
    assert usage["cost_total_usd"] == pytest.approx(0.3)
