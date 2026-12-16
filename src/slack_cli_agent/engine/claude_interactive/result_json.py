"""One JSON object shaped like the result of `claude -p --output-format json`."""

from __future__ import annotations

import json
from typing import Any

from slack_cli_agent.engine.claude_interactive.completion import Completion
from slack_cli_agent.engine.claude_interactive.transcript_delta import TranscriptDelta

SUBTYPE_SUCCESS = "success"
SUBTYPE_ERROR = "error_during_execution"


def build_result(
    completion: Completion, delta: TranscriptDelta, *, session_id: str | None, duration_ms: int,
) -> dict[str, Any]:
    """The result object the existing ClaudeEngine.parse reads.

    modelUsage rows carry no costUSD, which parse reads as an unknown cost.
    A turn that ended at the cap with no final text is an error.
    """
    text = completion.last_assistant_message or ""
    is_error = completion.is_error or not text
    if completion.is_error:
        text = completion.error_text or text
    return {
        "type": "result",
        "subtype": SUBTYPE_ERROR if is_error else SUBTYPE_SUCCESS,
        "is_error": is_error,
        "result": text,
        "session_id": session_id or completion.session_id,
        "num_turns": delta.num_turns,
        "duration_ms": duration_ms,
        "usage": dict(delta.usage),
        "modelUsage": {model: dict(row) for model, row in delta.model_usage.items()},
        "interactive": {
            "completion_reason": completion.reason,
            "prompt_id": completion.prompt_id,
            "stop_hook_active": completion.stop_hook_active,
            "teammate_count": completion.teammate_count,
            "model": delta.model,
        },
    }


def render_result(
    completion: Completion, delta: TranscriptDelta, *, session_id: str | None, duration_ms: int,
) -> str:
    return json.dumps(
        build_result(completion, delta, session_id=session_id, duration_ms=duration_ms),
        ensure_ascii=False,
    )
