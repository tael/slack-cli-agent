"""One JSON object shaped like the result of `claude -p --output-format json`."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from slack_cli_agent.engine.claude_interactive.completion import INCOMPLETE_REASONS, Completion
from slack_cli_agent.engine.claude_interactive.transcript_delta import TranscriptDelta

SUBTYPE_SUCCESS = "success"
SUBTYPE_ERROR = "error_during_execution"
TERMINAL_API_ERROR = "api_error"


def build_result(
    completion: Completion, delta: TranscriptDelta, *, session_id: str | None, duration_ms: int,
    interactive_extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The result object the existing ClaudeEngine.parse reads.

    modelUsage rows carry no costUSD, which parse reads as an unknown cost.
    A turn that ended at the cap with no final text is an error.
    """
    text = completion.last_assistant_message or ""
    is_error = completion.is_error or not text
    if completion.is_error:
        text = completion.error_text or text
    payload: dict[str, Any] = {
        "type": "result",
        "subtype": SUBTYPE_ERROR if is_error and not completion.is_error else SUBTYPE_SUCCESS,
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
            **({"incomplete": True} if completion.reason in INCOMPLETE_REASONS else {}),
            **(interactive_extra or {}),
        },
    }
    if delta.thinking_tokens is not None:
        payload["usage"]["output_tokens_details"] = {"thinking_tokens": delta.thinking_tokens}
    if delta.total_cost_usd is not None:
        payload["total_cost_usd"] = delta.total_cost_usd
    if completion.is_error:
        # What `claude -p` prints for an API failure: subtype stays success.
        payload["terminal_reason"] = TERMINAL_API_ERROR
        payload["api_error_status"] = delta.api_error_status
    return payload


def render_result(
    completion: Completion, delta: TranscriptDelta, *, session_id: str | None, duration_ms: int,
    interactive_extra: Mapping[str, Any] | None = None,
) -> str:
    return json.dumps(
        build_result(
            completion, delta, session_id=session_id, duration_ms=duration_ms,
            interactive_extra=interactive_extra,
        ),
        ensure_ascii=False,
    )


def incomplete_result(reason: str, *, teammate_count: int, duration_ms: int) -> str:
    """Result object for a turn that ended without a completion (timeout, process exit).

    It carries only the interactive block, so the audit row can say how the
    turn was cut off; the caller still reports the failure from its own
    exit code or timeout.
    """
    return json.dumps({
        "type": "result", "subtype": SUBTYPE_ERROR, "is_error": True, "result": "",
        "duration_ms": duration_ms,
        "interactive": {
            "execution_path": "interactive", "completion_reason": reason, "incomplete": True,
            "teammate_count": teammate_count,
        },
    }, ensure_ascii=False)
