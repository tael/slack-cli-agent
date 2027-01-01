"""PostToolUse hook: give the main the worker reports its script dropped.

A REPL script that starts workers without awaiting them does not leave them in
the background: the call returns only once they have all finished, and what
they reported is thrown away. The main then knows neither what they did nor
what they left open. Claude Code keeps each worker's transcript with the id of
the script call that started it, so the final reports are read from there.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import contextlib
import json
import re
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()

#: The tool whose calls are scripts that can call other tools.
SCRIPT_TOOL = "REPL"

#: Claude Code's own warning on a script that ended before a worker returned.
_LEFT_BEHIND = re.compile(r"still running when the script ended.*?results came:[^.]*\b(?:Agent|Task)\b", re.DOTALL)

MAX_REPORT_CHARS = 4_000

NOTICE = (
    "[버려진 작업자 보고] 스크립트가 작업자를 `await` 하지 않고 끝나 보고가 결과에 실리지 않았다. "
    "작업자는 백그라운드에 남지 않았고, 이 호출은 작업자가 모두 끝난 뒤에 돌아왔다. "
    "아래가 이 스크립트가 부른 작업자의 마지막 보고다. 같은 일을 다시 맡기지 말고 이 내용을 답과 다음 작업에 쓴다."
)


def _final_report(path: Path) -> str:
    """The text of the worker's last response; empty when it ended on a tool call."""
    for record in reversed(hookkit.read_records(path)):
        if record.get("type") != "assistant":
            continue
        content = hookkit.message_content(record)
        return "\n".join(
            str(block.get("text") or "") for block in (content if isinstance(content, list) else [])
            if isinstance(block, Mapping) and block.get("type") == "text"
        ).strip()
    return ""


def _workers(transcript: Path, script_id: str) -> Iterator[tuple[str, Path]]:
    """(description, transcript) of each worker the script call started."""
    for meta_path in sorted((transcript.with_suffix("") / "subagents").glob("agent-*.meta.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(meta, Mapping) and meta.get("enclosingToolUseId") == script_id:
            yield str(meta.get("description") or ""), meta_path.with_name(
                meta_path.name.removesuffix(".meta.json") + ".jsonl")


def _entry(description: str, path: Path) -> str:
    report = _final_report(path)
    if not report:
        return f"## {description}\n마지막 보고가 없다. 기록 : {path}"
    if len(report) > MAX_REPORT_CHARS:
        report = f"{report[:MAX_REPORT_CHARS]}\n(뒤를 잘랐다. 기록 : {path})"
    return f"## {description}\n{report}"


def context_for(data: Mapping[str, Any]) -> str:
    """The dropped reports of the script call in ``data``; empty when it dropped none."""
    response = data.get("tool_response")
    script_id, transcript = data.get("tool_use_id"), data.get("transcript_path")
    if data.get("tool_name") != SCRIPT_TOOL or not isinstance(response, Mapping) or not script_id or not transcript:
        return ""
    if not _LEFT_BEHIND.search(str(response.get("stderr") or "")):
        return ""
    entries = [_entry(description, path) for description, path in _workers(Path(transcript), str(script_id))]
    return "\n\n".join([NOTICE, *entries]) if entries else ""


def main() -> int:
    with contextlib.suppress(Exception):
        text = context_for(json.load(sys.stdin))
        if text:
            print(json.dumps({
                "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text},
            }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
