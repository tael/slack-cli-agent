"""PostToolUse hook: cap a huge tool result before it enters the context.

A result over MAX_CHARS is saved whole under ``$SCA_STATE_DIR/tool-output/``
and the model sees only its head plus the saved path, so it can Read the rest
by offset/limit.

Replacement
- ``updatedToolOutput`` swaps the visible result when the response shape is
  known: a plain string, ``stdout`` (Bash), ``result`` (WebFetch) or a
  ``content`` list of text blocks (MCP).
- Any other shape cannot be swapped safely, so only an ``additionalContext``
  note with the saved path is sent.
- Read is exempt (it has its own offset/limit, and a capped re-read would loop);
  Agent/Task results are a worker's report and stay whole.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

HOOK_SCRIPT = Path(__file__).resolve()

MAX_CHARS = 20_000
HEAD_CHARS = 4_000
STATE_DIR_ENV = "SCA_STATE_DIR"
OUTPUT_DIR_NAME = "tool-output"
EXEMPT_TOOLS = frozenset({"Read", "Agent", "Task"})
_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]")


def output_dir(env: Any = None) -> Path:
    """Where full outputs go: under SCA_STATE_DIR like the other hook files,
    the system temp dir when the variable is missing."""
    environ = env if env is not None else os.environ
    base = (environ.get(STATE_DIR_ENV) or "").strip()
    return (Path(base) if base else Path(tempfile.gettempdir())) / OUTPUT_DIR_NAME


def notice(path: Path) -> str:
    return f"전문 저장 경로 : {path}, Read offset/limit 로 다시 읽기"


def capped_text(text: str, path: Path) -> str:
    return f"{text[:HEAD_CHARS]}\n\n[출력이 {MAX_CHARS}자를 넘어 앞 {HEAD_CHARS}자만 싣는다]\n{notice(path)}"


def _text_blocks(content: Any) -> list[str] | None:
    if not isinstance(content, list) or not content:
        return None
    for block in content:
        if not (isinstance(block, dict) and block.get("type", "text") == "text" and isinstance(block.get("text"), str)):
            return None
    return [str(b["text"]) for b in content]


def response_text(response: Any) -> str:
    """The visible text of a tool response, whatever its shape."""
    if isinstance(response, str):
        return response
    if isinstance(response, dict):
        if isinstance(response.get("stdout"), str):
            return "\n".join(str(response[k]) for k in ("stdout", "stderr") if response.get(k))
        if isinstance(response.get("result"), str):
            return str(response["result"])
        blocks = _text_blocks(response.get("content"))
        if blocks is not None:
            return "\n".join(blocks)
    return json.dumps(response, ensure_ascii=False, default=str)


def replace_output(response: Any, path: Path, text: str) -> Any | None:
    """The response with its text swapped for the capped one, or None when the
    shape is not one we can swap."""
    short = capped_text(text, path)
    if isinstance(response, str):
        return short
    if not isinstance(response, dict):
        return None
    if isinstance(response.get("stdout"), str):
        return {**response, "stdout": short, "stderr": ""}
    if isinstance(response.get("result"), str):
        return {**response, "result": short}
    blocks = _text_blocks(response.get("content"))
    if blocks is not None:
        return {**response, "content": [{**response["content"][0], "text": short}]}
    return None


def save_full(text: str, session: str, directory: Path) -> Path:
    """Write the full text to a new ``<session>-<seq>.txt``.

    The file is created with O_EXCL: hooks of one session run as concurrent
    processes and could pick the same seq, so a taken name moves on to the next.
    """
    directory.mkdir(parents=True, exist_ok=True)
    stem = _UNSAFE.sub("_", session)[:64] or "turn"
    seq = len(list(directory.glob(f"{stem}-*.txt")))
    while True:
        seq += 1
        path = directory / f"{stem}-{seq}.txt"
        try:
            dest = path.open("x", encoding="utf-8")
        except FileExistsError:
            continue
        with dest:
            dest.write(text)
        return path


def handle(data: dict[str, Any], env: Any = None) -> dict[str, Any] | None:
    """The hook reply for one payload, or None. Never raises."""
    with contextlib.suppress(Exception):
        if str(data.get("tool_name") or "") in EXEMPT_TOOLS:
            return None
        response = data.get("tool_response")
        text = response_text(response)
        if len(text) <= MAX_CHARS:
            return None
        path = save_full(text, str(data.get("session_id") or ""), output_dir(env))
        out: dict[str, Any] = {"hookEventName": "PostToolUse"}
        replaced = replace_output(response, path, text)
        if replaced is not None:
            out["updatedToolOutput"] = replaced
        else:
            out["additionalContext"] = f"직전 도구 출력이 {MAX_CHARS}자를 넘었다. {notice(path)}"
        return {"hookSpecificOutput": out}
    return None


def main(argv: list[str]) -> int:
    with contextlib.suppress(Exception):
        data = json.load(sys.stdin)
        reply = handle(data) if isinstance(data, dict) else None
        if reply is not None:
            print(json.dumps(reply, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
