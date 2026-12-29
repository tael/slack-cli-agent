"""Reads the result object out of a claude run's stdout."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from slack_cli_agent.core.jsonl import jsonl_lines


def result_event(stdout: str) -> Mapping[str, Any] | None:
    """The result object out of a claude -p run's stdout.

    `--output-format json` prints either a single result object or an array
    of events ending in one; stream-json prints one event per line. All three
    carry the same keys on the result itself.
    """
    try:
        payload = json.loads(stdout or "")
    except (json.JSONDecodeError, TypeError):
        return _last_result_line(stdout)
    if isinstance(payload, Mapping):
        return payload
    if isinstance(payload, list):
        return _last_result(payload)
    return None


def event_list(stdout: str) -> list[Any]:
    """Every event of a claude run's stdout, whether it is an array, one object or one event per line."""
    try:
        payload = json.loads(stdout or "")
    except (json.JSONDecodeError, TypeError):
        return _event_lines(stdout)
    if isinstance(payload, list):
        return payload
    return [payload]


def main_model(stdout: str) -> str | None:
    """The model of the last main-thread assistant message; None when the output holds no such event.

    A worker's message carries its parent tool call. A name in angle brackets
    marks text the CLI wrote itself.
    """
    for event in reversed(event_list(stdout)):
        if not isinstance(event, Mapping) or event.get("type") != "assistant" or event.get("parent_tool_use_id"):
            continue
        message = event.get("message")
        model = message.get("model") if isinstance(message, Mapping) else None
        if isinstance(model, str) and model and not model.startswith("<"):
            return model
    return None


def background_tasks_pending(event: Mapping[str, Any]) -> bool | None:
    """Whether a background_tasks_changed event lists unfinished tasks; None for any other event."""
    if event.get("type") != "system" or event.get("subtype") != "background_tasks_changed":
        return None
    return bool(event.get("tasks"))


def _last_result(events: Iterable[Any]) -> Mapping[str, Any] | None:
    for event in reversed(list(events)):
        if isinstance(event, Mapping) and event.get("type") == "result":
            return event
    return None


def _event_lines(stdout: str) -> list[Any]:
    events: list[Any] = []
    for line in jsonl_lines(stdout or ""):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def _last_result_line(stdout: str) -> Mapping[str, Any] | None:
    return _last_result(_event_lines(stdout))
