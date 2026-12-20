from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from slack_cli_agent.slack import action_hooks as ah


def click(action_id: str, kind: str = "block_actions") -> dict[str, Any]:
    return {"type": kind, "user": {"id": "U1"}, "actions": [{"action_id": action_id, "value": "B"}]}


def make(tmp_path: Path) -> tuple[ah.ActionHooks, list[tuple[list[str], str]]]:
    calls: list[tuple[list[str], str]] = []
    (tmp_path / "quiz").write_text("#!/bin/sh\n")
    hooks = ah.ActionHooks(tmp_path, runner=lambda a, s, t: calls.append((a, s)), background=False)
    return hooks, calls


def test_hook_name_reads_prefix_and_rest() -> None:
    assert ah.hook_name(click("hook:quiz:B")) == "quiz"
    assert ah.hook_name(click("hook:quiz")) == "quiz"


def test_hook_name_rejects_other_clicks() -> None:
    assert ah.hook_name(click("secure_input_open")) is None
    assert ah.hook_name(click("hook:../x")) is None
    assert ah.hook_name(click("hook:quiz", kind="view_submission")) is None


def test_handle_runs_script_with_payload(tmp_path: Path) -> None:
    hooks, calls = make(tmp_path)
    hooks.handle(click("hook:quiz:B"))
    assert calls[0][0] == [str(tmp_path / "quiz")]
    assert json.loads(calls[0][1])["actions"][0]["value"] == "B"


def test_handle_skips_missing_script(tmp_path: Path) -> None:
    hooks, calls = make(tmp_path)
    hooks.handle(click("hook:other"))
    assert calls == []


def test_route_sends_non_hook_clicks_to_fallback(tmp_path: Path) -> None:
    hooks, calls = make(tmp_path)
    seen: list[Any] = []

    def fallback(payload: Any) -> dict[str, Any]:
        seen.append(payload)
        return {"ok": True}

    handler = ah.route(hooks, fallback)
    assert handler(click("hook:quiz:A")) is None
    assert handler(click("secure_input_open")) == {"ok": True}
    assert len(calls) == 1 and len(seen) == 1


def test_route_without_fallback_drops_other_clicks(tmp_path: Path) -> None:
    hooks, calls = make(tmp_path)
    assert ah.route(hooks, None)(click("other")) is None
    assert calls == []
