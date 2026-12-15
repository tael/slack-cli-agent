"""Settle a planner reply through the real PostToolUse hook, the way a turn does."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.guard import plan_start as ps
from slack_cli_agent.guard.posttool import plan_agent_result as par


def pending(transcript: str, request: str = "요청", context: str = "") -> None:
    Path(transcript).parent.mkdir(parents=True, exist_ok=True)
    ps.prompt_path(transcript).write_text(request, encoding="utf-8")
    if context:
        ps.context_path(transcript).write_text(context, encoding="utf-8")
    ps.plan_path(transcript).write_text(json.dumps({"status": "pending", "started_at": time.time()}))


def settle(
    monkeypatch: pytest.MonkeyPatch, transcript: str, reply: Any, request: str = "요청",
) -> dict[str, Any]:
    """The plan file after the planner subagent replied; reply is a plan object or the raw text."""
    monkeypatch.setenv("PLAN_GATE", "3")
    monkeypatch.setenv("AGENT_DELEGATION", "1")
    if not ps.plan_path(transcript).exists():
        pending(transcript, request)
    text = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
    par.handle({
        "hook_event_name": "PostToolUse", "transcript_path": transcript, "tool_name": "Agent",
        "tool_input": {"subagent_type": "planner", "prompt": request},
        "tool_response": {"status": "completed", "content": [{"type": "text", "text": text}]},
    })
    record: dict[str, Any] = json.loads(ps.plan_path(transcript).read_text(encoding="utf-8"))
    return record


def plan_env(pipeline: Any, tier: str = "owner", config: Any = None, tools: Any = None) -> dict[str, str]:
    """The plan environment of a turn that can delegate; the planner is a subagent, so a turn that
    cannot has none."""
    from slack_cli_agent.engine.tool_selection import ToolSelection

    pipeline._can_delegate = lambda _tools: True
    return dict(pipeline._plan_gate_env(tier, config, tools or ToolSelection.allow(["Agent", "Read"])))
