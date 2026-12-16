"""Reads the result object out of a claude run's stdout."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any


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


def _last_result(events: Iterable[Any]) -> Mapping[str, Any] | None:
    for event in reversed(list(events)):
        if isinstance(event, Mapping) and event.get("type") == "result":
            return event
    return None


def _last_result_line(stdout: str) -> Mapping[str, Any] | None:
    events: list[Any] = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return _last_result(events)
