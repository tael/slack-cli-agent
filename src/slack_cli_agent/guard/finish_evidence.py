"""Counts of what a turn did, recorded beside a give-up or left-pending finding.

The counts are a record for later reading; nothing may block on them. Lookups and
errors come from the main transcript since the request and from the files of
the workers that transcript's tool results name.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from slack_cli_agent.guard import hookkit

_NOT_LOOKUPS = frozenset({"Agent", "Task", "Edit", "Write", "MultiEdit", "NotebookEdit", "TodoWrite"})
_AGENT_ID = re.compile(r"[A-Za-z0-9_-]+")
@dataclass(frozen=True)
class _Result:
    at: str
    error: bool
    denied: bool
    lookup: bool


def _scan(rows: Sequence[Mapping[str, object]]) -> tuple[int, list[_Result]]:
    """The lookup calls and the tool results of one transcript, each id once."""
    names: dict[str, str] = {}
    results: dict[str, _Result] = {}
    for row in rows:
        content = hookkit.message_content(row) if row.get("type") in ("user", "assistant") else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, Mapping):
                continue
            if block.get("type") == "tool_use":
                names[str(block.get("id"))] = str(block.get("name"))
            elif block.get("type") == "tool_result":
                use_id = str(block.get("tool_use_id"))
                results.setdefault(use_id, _Result(
                    at=str(row.get("timestamp") or ""),
                    error=bool(block.get("is_error")),
                    denied=hookkit.is_hook_denied(hookkit.result_text(block)),
                    lookup=use_id in names and names[use_id] not in _NOT_LOOKUPS,
                ))
    lookups = sum(1 for name in names.values() if name not in _NOT_LOOKUPS)
    return lookups, list(results.values())


def _worker_ids(rows: Sequence[Mapping[str, object]]) -> list[str]:
    ids: dict[str, None] = {}
    for row in rows:
        result = row.get("toolUseResult")
        agent = str(result.get("agentId") or "") if isinstance(result, Mapping) else ""
        if _AGENT_ID.fullmatch(agent):
            ids[agent] = None
    return list(ids)


def _followed(results: Sequence[_Result], main: Sequence[_Result]) -> list[bool]:
    """For each result, whether a success came after it: later in the same
    transcript, or a later main lookup (``main`` is empty for the main rows)."""
    later_ok = False
    flags: list[bool] = []
    for result in reversed(results):
        flags.append(later_ok or any(
            m.lookup and not m.error and result.at and m.at > result.at for m in main
        ))
        later_ok = later_ok or not result.error
    return flags[::-1]


def turn_evidence(rows: Sequence[Mapping[str, object]], transcript_path: str) -> dict[str, Any]:
    """The counts for the request the last rows answer; ``turn`` is "" without a prompt id."""
    turn_rows = hookkit.rows_since_request(rows)
    main_lookups, main_results = _scan(turn_rows)
    graded = list(zip(main_results, _followed(main_results, ()), strict=True))
    workers = _worker_ids(turn_rows)
    worker_dir = Path(transcript_path).with_suffix("") / "subagents"
    worker_lookups = 0
    for agent in workers:
        lookups, results = _scan(hookkit.read_records(worker_dir / f"agent-{agent}.jsonl", tail_bytes=None))
        worker_lookups += lookups
        graded += zip(results, _followed(results, main_results), strict=True)
    return {
        "turn": str(turn_rows[0].get("promptId") or "") if turn_rows else "",
        "main_lookups": main_lookups,
        "workers": len(workers),
        "worker_lookups": worker_lookups,
        "errors": sum(r.error for r, _ in graded),
        "guard_denials": sum(r.denied for r, _ in graded),
        "errors_followed": sum(r.error and after for r, after in graded),
        "errors_unfollowed": sum(r.error and not after for r, after in graded),
        "denials_unfollowed": sum(r.denied and not after for r, after in graded),
    }
