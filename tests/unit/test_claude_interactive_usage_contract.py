"""The rebuilt interactive result reports usage the way `claude -p` does.

Measured on session 4db5df17 (a `-p` run whose audit recorded the result):
`usage` was the main thread only (opus 12 / 4910 / 52982 / 270090, the deduped
main-transcript sum) while three subagent files held sonnet and haiku tokens
that showed up only in the session-cumulative `modelUsage` and cost.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from slack_cli_agent.engine.claude_interactive.transcript_delta import (
    compute_delta,
    transcript_size,
)

SESSION = "4db5df17-bdc8-4fea-8132-1abd40441aef"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "claude_interactive" / "transcripts"
MAIN_USAGE = {
    "input_tokens": 12, "output_tokens": 4910,
    "cache_creation_input_tokens": 52982, "cache_read_input_tokens": 270090,
}


def copy_session(tmp_path: Path, *, keep_cost_state: bool = True) -> Path:
    shutil.copy(FIXTURES / f"{SESSION}.jsonl", tmp_path / f"{SESSION}.jsonl")
    shutil.copytree(FIXTURES / SESSION, tmp_path / SESSION)
    path = tmp_path / f"{SESSION}.jsonl"
    if not keep_cost_state:
        lines = [line for line in path.read_text().splitlines() if '"cost-state"' not in line]
        path.write_text("\n".join(lines) + "\n")
    return path


def append_rows(path: Path, *rows: dict) -> None:
    with path.open("a") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def assistant(message_id: str, model: str, **usage: int) -> dict:
    return {"type": "assistant", "message": {"id": message_id, "model": model, "usage": usage}}


def test_usage_is_main_thread_only_and_matches_p(tmp_path: Path) -> None:
    delta = compute_delta(copy_session(tmp_path), 0)
    assert delta.usage == MAIN_USAGE
    assert delta.num_turns == 6


def test_model_usage_and_cost_are_session_cumulative_with_subagents(tmp_path: Path) -> None:
    delta = compute_delta(copy_session(tmp_path), 0)
    assert set(delta.model_usage) == {"claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"}
    assert delta.model_usage["claude-opus-5-5"]["outputTokens"] == MAIN_USAGE["output_tokens"]
    assert delta.model_usage["claude-sonnet-5-5"]["outputTokens"] == 5563
    assert delta.total_cost_usd == 0.8004525999999998


def test_model_usage_without_cost_state_still_includes_subagent_tokens(tmp_path: Path) -> None:
    delta = compute_delta(copy_session(tmp_path, keep_cost_state=False), 0)
    assert delta.usage == MAIN_USAGE
    assert delta.model_usage["claude-opus-5-5"]["cacheReadInputTokens"] == MAIN_USAGE["cache_read_input_tokens"]
    assert delta.model_usage["claude-sonnet-5-5"]["outputTokens"] == 3623 + 1940
    assert delta.model_usage["claude-haiku-5-5"]["outputTokens"] == 1225
    assert delta.total_cost_usd is None


def test_later_turn_usage_excludes_earlier_turn_and_subagent_rows(tmp_path: Path) -> None:
    path = copy_session(tmp_path)
    offset = transcript_size(path)
    new_main = assistant("msg_new_main", "claude-opus-5-5", input_tokens=2, output_tokens=7,
                         cache_creation_input_tokens=0, cache_read_input_tokens=100)
    # A subagent request of this turn, plus one repeated under a main message id.
    new_sub = assistant("msg_new_sub", "claude-sonnet-5-5", input_tokens=1, output_tokens=40,
                        cache_creation_input_tokens=0, cache_read_input_tokens=9)
    append_rows(path, new_main, new_main)
    sub_file = next((tmp_path / SESSION / "subagents").glob("*.jsonl"))
    append_rows(sub_file, new_sub, new_sub, new_main)
    delta = compute_delta(path, offset)
    assert delta.usage == {"input_tokens": 2, "output_tokens": 7,
                           "cache_creation_input_tokens": 0, "cache_read_input_tokens": 100}
    assert delta.num_turns == 1
    # No cost-state after the offset: the fallback is cumulative and counts each message id once.
    assert delta.model_usage["claude-opus-5-5"]["outputTokens"] == MAIN_USAGE["output_tokens"] + 7
    assert delta.model_usage["claude-sonnet-5-5"]["outputTokens"] == 3623 + 1940 + 40
