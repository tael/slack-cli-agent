"""What a turn had done when it was cut off, read from the Claude session transcript."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from .transcript import ClaudeTranscriptReader, _read_timestamped_lines

LAST_TEXT_MAX_CHARS = 500


@dataclass(frozen=True)
class TurnProgress:
    last_text: str
    tool_counts: tuple[tuple[str, int], ...]
    tool_errors: int


def read_turn_progress(
    reader: ClaudeTranscriptReader, session_id: str, since_ts: float,
) -> TurnProgress | None:
    """The main thread's last text and its answered tool calls at or after since_ts.

    None when the file is missing or the turn left nothing in it.
    """
    lines = _read_timestamped_lines(reader.transcript_path(session_id))
    last_text = ""
    names: dict[str, str] = {}
    counts: Counter[str] = Counter()
    errors = 0
    for ts, data in sorted(lines, key=lambda item: item[0]):
        if ts < since_ts or data.get("isSidechain") is True:
            continue
        message = data.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            last_text, errors = _absorb(block, data.get("type"), names, counts, last_text, errors)
    if not last_text and not counts:
        return None
    return TurnProgress(
        last_text=_clipped(last_text),
        tool_counts=tuple(counts.most_common()),
        tool_errors=errors,
    )


def _clipped(text: str) -> str:
    return text if len(text) <= LAST_TEXT_MAX_CHARS else text[: LAST_TEXT_MAX_CHARS - 1] + "…"


def _absorb(
    block: dict[str, Any], role: object, names: dict[str, str], counts: Counter[str],
    last_text: str, errors: int,
) -> tuple[str, int]:
    kind = block.get("type")
    if role == "assistant" and kind == "text" and str(block.get("text") or "").strip():
        return str(block["text"]).strip(), errors
    if role == "assistant" and kind == "tool_use":
        names[str(block.get("id") or "")] = str(block.get("name") or "")
    elif role == "user" and kind == "tool_result":
        name = names.get(str(block.get("tool_use_id") or ""))
        if name:
            counts[name] += 1
            errors += 1 if block.get("is_error") is True else 0
    return last_text, errors
