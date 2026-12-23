"""Per-turn usage and session-cumulative modelUsage from a session transcript.

An interactive turn prints no result object, so the numbers `claude -p` would
report are rebuilt from assistant rows. The transcript writes one row per
content block, all carrying the same message id and usage, so rows are counted
once per message id.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..usage import native_thinking_tokens

SYNTHETIC_MODEL = "<synthetic>"

#: Result-object usage key for each transcript usage key.
USAGE_KEYS = (
    "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
)

#: modelUsage row key for each transcript usage key.
MODEL_USAGE_KEYS: Mapping[str, str] = {
    "input_tokens": "inputTokens",
    "output_tokens": "outputTokens",
    "cache_creation_input_tokens": "cacheCreationInputTokens",
    "cache_read_input_tokens": "cacheReadInputTokens",
}


#: Audit usage field for each modelUsage row key of a cost-state row.
AUDIT_TABLE_KEYS: Mapping[str, str] = {
    "input_tokens": "inputTokens",
    "output_tokens": "outputTokens",
    "cache_creation_tokens": "cacheCreationInputTokens",
    "cache_read_tokens": "cacheReadInputTokens",
}


def audit_table(model_usage: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """A cost-state modelUsage table in the audit row's per-model shape; cost_usd only where the row has one."""
    table: dict[str, dict[str, Any]] = {}
    for model, row in model_usage.items():
        entry: dict[str, Any] = {}
        for field_name, native in AUDIT_TABLE_KEYS.items():
            value = row.get(native)
            entry[field_name] = value if isinstance(value, int) and not isinstance(value, bool) else 0
        cost = row.get("costUSD")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            entry["cost_usd"] = float(cost)
        table[str(model)] = entry
    return table


@dataclass(frozen=True)
class TranscriptDelta:
    usage: dict[str, int]
    num_turns: int
    model: str | None
    model_usage: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Session-cumulative cost of the newest cost-state row written after the offset.
    total_cost_usd: float | None = None
    #: apiErrorStatus of the synthetic error row written after the offset.
    api_error_status: int | None = None
    #: Sum over the messages that report it; None when none does.
    thinking_tokens: int | None = None


def transcript_size(path: Path) -> int:
    """Byte offset to record before a turn; 0 when the file does not exist yet."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _rows(path: Path, offset: int = 0) -> Iterator[Mapping[str, Any]]:
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            for line in handle:
                try:
                    row = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if isinstance(row, Mapping):
                    yield row
    except OSError:
        return


def _assistant_messages(path: Path, offset: int = 0) -> dict[str, Mapping[str, Any]]:
    """Last row per message id, in first-seen order."""
    found: dict[str, Mapping[str, Any]] = {}
    for index, row in enumerate(_rows(path, offset)):
        message = row.get("message")
        if row.get("type") != "assistant" or not isinstance(message, Mapping):
            continue
        key = str(message.get("id") or f"{path}:{offset}:{index}")
        found[key] = message
    return found


def _count(usage: Mapping[str, Any], key: str) -> int:
    value = usage.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _real_model(message: Mapping[str, Any]) -> str | None:
    model = message.get("model")
    if isinstance(model, str) and model and model != SYNTHETIC_MODEL:
        return model
    return None


def session_files(transcript: Path, session_dir: Path | None = None) -> list[Path]:
    directory = session_dir if session_dir is not None else transcript.with_suffix("")
    return [transcript, *sorted((directory / "subagents").glob("*.jsonl"))]


def compute_delta(
    transcript: Path, offset: int, *, session_dir: Path | None = None,
) -> TranscriptDelta:
    """Usage, turn count and model for rows after `offset`, plus whole-session modelUsage."""
    usage = dict.fromkeys(USAGE_KEYS, 0)
    model: str | None = None
    turns = 0
    thinking: int | None = None
    for message in _assistant_messages(transcript, offset).values():
        turns += 1
        row_usage = message.get("usage")
        if isinstance(row_usage, Mapping):
            for key in USAGE_KEYS:
                usage[key] += _count(row_usage, key)
            spent = native_thinking_tokens(row_usage)
            if spent is not None:
                thinking = (thinking or 0) + spent
        model = _real_model(message) or model
    cost_state, error_status = _scan_rows(transcript, offset)
    cost_usage = cost_state.get("modelUsage") if cost_state else None
    if isinstance(cost_usage, Mapping) and cost_usage:
        model_usage: dict[str, dict[str, Any]] = {
            str(name): dict(row) for name, row in cost_usage.items() if isinstance(row, Mapping)
        }
    else:
        model_usage = _model_usage(session_files(transcript, session_dir))
    cost = cost_state.get("totalCostUSD") if cost_state else None
    return TranscriptDelta(
        usage=usage, num_turns=turns, model=model, model_usage=model_usage,
        total_cost_usd=float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
        api_error_status=error_status, thinking_tokens=thinking,
    )


def has_cost_state(transcript: Path, offset: int) -> bool:
    """Whether a cost-state row exists after offset."""
    return _scan_rows(transcript, offset)[0] is not None


def _scan_rows(path: Path, offset: int) -> tuple[Mapping[str, Any] | None, int | None]:
    """The newest cost-state row and the API error status after offset."""
    cost_state: Mapping[str, Any] | None = None
    status: int | None = None
    for row in _rows(path, offset):
        if row.get("type") == "cost-state":
            cost_state = row
        elif row.get("isApiErrorMessage"):
            value = row.get("apiErrorStatus")
            status = value if isinstance(value, int) and not isinstance(value, bool) else status
    return cost_state, status


def _model_usage(files: list[Path]) -> dict[str, dict[str, int]]:
    table: dict[str, dict[str, int]] = {}
    seen: set[str] = set()
    for path in files:
        for key, message in _assistant_messages(path).items():
            model = _real_model(message)
            row_usage = message.get("usage")
            if model is None or not isinstance(row_usage, Mapping) or key in seen:
                continue
            seen.add(key)
            row = table.setdefault(model, dict.fromkeys(MODEL_USAGE_KEYS.values(), 0))
            for native, camel in MODEL_USAGE_KEYS.items():
                row[camel] += _count(row_usage, native)
    return table
