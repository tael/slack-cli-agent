#!/usr/bin/env python3
"""Gemini worker hit rate from a bot's audit.jsonl and gemini_fallback.jsonl.

A shadow-hit turn is a request audit row whose route_shadow_workflow is the
gemini worker. It counts as served when a gemini_ok row carries the same turn id
("<channel>:<message_ts>"), and as fallen back when a gemini_fallback row does.

    python3 tools/gemini_hit_rate.py <state dir> [--check]
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

SHADOW_WORKFLOW = "gemini-worker"
MIN_SERVED_RATE = 0.7
MAX_FALLBACK_RATE = 0.2
MIN_SHADOW_TURNS = 20


def _rows(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _turn_ids(rows: Iterable[Mapping[str, Any]], kind: str) -> set[str]:
    return {str(r.get("turn_id")) for r in rows if r.get("kind") == kind and r.get("turn_id")}


def compute(audit: list[dict[str, Any]], runs: list[dict[str, Any]]) -> dict[str, Any]:
    requests = [r for r in audit if r.get("kind") == "request"]
    shadow = {
        f"{r.get('channel')}:{r.get('message_ts')}"
        for r in requests
        if r.get("route_shadow_workflow") == SHADOW_WORKFLOW
    }
    served = shadow & _turn_ids(runs, "gemini_ok")
    fell_back = shadow & _turn_ids(runs, "gemini_fallback")
    attempted = len(served | fell_back)
    return {
        "requests": len(requests),
        "shadow_turns": len(shadow),
        "served_turns": len(served),
        "fallback_turns": len(fell_back),
        "served_rate": len(served) / len(shadow) if shadow else 0.0,
        "fallback_rate": len(fell_back) / attempted if attempted else 0.0,
    }


def passes(result: Mapping[str, Any]) -> bool:
    return (
        result["shadow_turns"] >= MIN_SHADOW_TURNS
        and result["served_rate"] >= MIN_SERVED_RATE
        and result["fallback_rate"] <= MAX_FALLBACK_RATE
    )


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: gemini_hit_rate.py <state dir> [--check]", file=sys.stderr)
        return 2
    state = Path(argv[0]).expanduser()
    result = compute(_rows(state / "audit.jsonl"), _rows(state / "gemini_fallback.jsonl"))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if "--check" not in argv or passes(result) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
