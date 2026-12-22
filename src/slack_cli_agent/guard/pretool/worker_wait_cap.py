"""PreToolUse guard: the main must not wait on a slow read-only worker for ever.

A worker's own tool calls pass through this hook with its ``agent_id``. Once a
read-only worker has run past WORKER_WAIT_SEC, every further tool call is
denied with an instruction to return what it has and mark what it could not
finish as unconfirmed, so the main gets a result and answers from it. The
Agent tool takes no timeout, so the worker's next tool call is where the wait
can be cut.

A worker is never cut when it writes: its type is not on the read-only list,
it already made a write call, or the call at hand is a write.

Runs inside guard/pretool/dispatch; ``<python> <this file>`` runs it alone.
Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit
    from slack_cli_agent.guard.pretool import lite_counter
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit
    from slack_cli_agent.guard.pretool import lite_counter

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "worker_wait_cap"

#: Start of every denial reason.
MARKER = "[작업자 대기 상한]"

#: Seconds a read-only worker may run before its next tool call is refused.
WORKER_WAIT_SEC = 90

#: Worker types that only look things up. Any other type may write, so it is not cut.
READ_ONLY_TYPES = frozenset({"lookup", "analyst", "probe", "verifier", "advisor"})

NESTED_ENVS = ("SCA_VERIFY_NESTED",)

REASON = (
    MARKER + " 이 작업자는 {elapsed}초째 일하고 있어 상한 {cap}초를 넘었다. 이 실행에 정해진 시간 상한이고 "
    "호출한 쪽이 결과를 기다리고 있다. 이 뒤의 도구 호출은 도구를 바꿔도 모두 거부된다. 다시 시도하지 말고 "
    "지금까지 얻은 결과만으로 바로 반환한다. 끝내지 못한 항목은 반환에 미확인으로 적는다."
)


def worker_transcript(data: Mapping[str, Any]) -> Path | None:
    """The worker's own transcript, beside the session transcript."""
    transcript = str(data.get("transcript_path") or "")
    agent_id = str(data.get("agent_id") or "").removeprefix("agent-")
    if not transcript.endswith(".jsonl") or not agent_id:
        return None
    return Path(transcript[: -len(".jsonl")]) / "subagents" / f"agent-{agent_id}.jsonl"


def _stamp(record: Mapping[str, Any]) -> float | None:
    value = record.get("timestamp")
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _tool_uses(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, Mapping) and b.get("type") == "tool_use"]


def started_and_wrote(path: Path) -> tuple[float | None, bool]:
    """When the worker's first record was written, and whether any call of it wrote."""
    started: float | None = None
    wrote = False
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None, False
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if started is None:
            started = _stamp(record)
        wrote = wrote or any(
            lite_counter.is_write_call(str(use.get("name") or ""), use.get("input") or {})
            for use in _tool_uses(record)
        )
    return started, wrote


def cut(call: hookkit.Call, now: float, cap: int = WORKER_WAIT_SEC) -> int | None:
    """Seconds the worker has run when this call should be refused, else None."""
    data = call.data
    if not data.get("agent_id") or any(call.env.get(name) for name in NESTED_ENVS):
        return None
    if str(data.get("agent_type") or "") not in READ_ONLY_TYPES:
        return None
    if lite_counter.is_write_call(call.tool_name, call.tool_input):
        return None
    path = worker_transcript(data)
    if path is None:
        return None
    started, wrote = started_and_wrote(path)
    if started is None or wrote or now - started <= cap:
        return None
    return int(now - started)


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    elapsed = cut(call, time.time())
    if elapsed is None:
        return None
    return hookkit.GuardResult(
        deny=REASON.format(elapsed=elapsed, cap=WORKER_WAIT_SEC),
        rule_id="worker_wait_cap",
        match=f"elapsed={elapsed}s",
    )


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
