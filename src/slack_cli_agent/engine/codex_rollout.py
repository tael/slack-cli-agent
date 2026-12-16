"""One turn's rollout items, for the codex finish review."""

from __future__ import annotations

from typing import Any

from .transcript import CodexTranscriptReader, _read_timestamped_lines


def rollout_items(reader: CodexTranscriptReader, session_id: str, since_ts: float) -> list[dict[str, Any]] | None:
    """Response items at or after since_ts, oldest first; None when the rollout file is missing."""
    path = reader.find_transcript_path(session_id)
    if path is None:
        return None
    items: list[dict[str, Any]] = []
    for ts, data in sorted(_read_timestamped_lines(path), key=lambda row: row[0]):
        payload = data.get("payload")
        if ts >= since_ts and data.get("type") == "response_item" and isinstance(payload, dict):
            items.append(payload)
    return items
