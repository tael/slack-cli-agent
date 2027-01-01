"""PreToolUse guard: stop a run of one-at-a-time lookups by denying the next one.

guard/posttool/parallel_nudge.py reminds the model to batch independent
lookups after every third single-call response. Each response is one more
model round trip, so a run of single lookups is the largest avoidable cost.

This hook turns the reminder into a decision. Within the current request
(everything after the last human input):

- when the previous ``RUN`` responses (default 9, SERIAL_READ_RUN) each made exactly one
  read-only call, and this call is read-only too, it is denied with a reason
  telling the model to put the remaining independent lookups in one response,
  or -- when it truly needs the previous result -- to repeat the same call.

Escape hatches:

- Repeating the call that was just denied (same tool, same input) is allowed.
  A denied response breaks the run, so a dependent chain is denied at most
  once every ``RUN + 1`` responses.
- A Bash call that bundles two or more distinct lookups (joined by ``;``,
  ``&&``, ``||`` or newlines; see parallel_nudge.is_bundled) is a batch too: it is allowed and
  breaks the run, because the instructions ask for exactly that.
- A call whose response already has another tool_use on record (a parallel
  batch) is allowed. Claude Code writes the sibling tool_use lines of one
  response a second or two apart and starts running the first one before the
  rest are written, so before denying the hook re-reads the transcript for up
  to ``SIBLING_WAIT_SEC`` seconds. A batch whose siblings still are not on
  record by then gets its first call denied.
- A call made by a script tool (REPL) is allowed. The script goes on to its
  next call without a model round trip, so a denial saves none and only leaves
  a hole in the script's output.

Reads are judged by parallel_nudge.is_read so the two hooks agree on what a
lookup is.

Like guard/finish_hook.py this script imports from the slack_cli_agent
package (for is_read), so the engine runs it with its own interpreter
(sys.executable) where the package is installed. When it is not importable
the src root next to this file is put on sys.path first.

Never fails the tool call -- every path ends in exit 0. A denial is
communicated through the PreToolUse JSON on stdout.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit, main_direct
    from slack_cli_agent.guard.hookkit import Response
    from slack_cli_agent.guard.posttool.parallel_nudge import (
        delegation_enabled,
        is_bundled,
        is_read,
        is_single_read,
    )
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, main_direct
    from slack_cli_agent.guard.hookkit import Response
    from slack_cli_agent.guard.posttool.parallel_nudge import (
        delegation_enabled,
        is_bundled,
        is_read,
        is_single_read,
    )

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "serial_read_guard"

#: Single-read responses in a row before the next read is denied.
DEFAULT_RUN = 9

#: Seconds to keep re-reading the transcript for sibling tool_use lines of
#: the current response before denying (see module docstring).
DEFAULT_SIBLING_WAIT_SEC = 1.5
_POLL_SEC = 0.25

#: Start of every denial reason. The denied call's tool_result carries this
#: text, which is how the next call recognises "this was just denied".
MARKER = "[연속 단건 조회]"

REASON_HEAD = (
    MARKER + " 이번 요청에서 조회를 한 응답에 하나씩 {run}번 연달아 불렀다. "
    "남은 조사를 `[계획 갱신]`으로 갈래마다 한 줄씩 적고, 앞 결과가 필요한 갈래는 의존을 표시하라. "
    "독립 갈래가 둘 이상이면 지금 한 응답에 함께 불러라. "
)
#: Only where AGENT_DELEGATION is set (the turn's tool list has Agent or Task).
REASON_DELEGATION = (
    "남은 갈래는 Agent(subagent_type=\"lookup\") 같은 작업자에게 맡기고 "
    "지시문에 범위, 목표, 금지 조건, 반환 형식을 적어라. "
)
REASON_TAIL = "앞 결과가 꼭 필요하면 같은 호출을 그대로 다시 불러라."
#: Callers match denied results on MARKER, which every variant starts with.
REASON = REASON_HEAD + REASON_TAIL


def build_reason(run: int, delegation: bool = False) -> str:
    return (REASON_HEAD + (REASON_DELEGATION if delegation else "") + REASON_TAIL).format(run=run)


def responses_since_prompt(records: list[dict[str, Any]], marker: str = MARKER) -> list[Response]:
    """This request's tool-calling responses, with the uses a guard using
    ``marker`` denied marked (this guard's MARKER unless another passes its
    own)."""
    return hookkit.responses_since_prompt(records, marker)


def judge(
    responses: list[Response],
    tool_use_id: str | None,
    name: str,
    tool_input: dict[str, Any],
    run_needed: int = DEFAULT_RUN,
) -> tuple[str, int]:
    """Decide one call. Returns (verdict, run) where verdict is one of
    ``deny``, ``not_read``, ``scripted``, ``batched``, ``retry``, ``short_run``.

    Pure function over the parsed transcript so the offline replay uses the
    exact same rule as the live hook.
    """
    if not is_read(name, tool_input):
        return "not_read", 0
    own = hookkit.find_use(responses, tool_use_id)
    if own is not None and own.ran_by:
        return "scripted", 0
    prior = responses
    current: Response | None = None
    for index, response in enumerate(responses):
        if tool_use_id and any(u.tool_use_id == tool_use_id for u in response.uses):
            current, prior = response, responses[:index]
            break
    if current is None and not tool_use_id and responses and any(
        u.name == name and u.tool_input == tool_input for u in responses[-1].uses
    ):
        # Older payloads carry no tool_use_id: take a matching last response
        # as this call's own so it is not counted towards its own run.
        current, prior = responses[-1], responses[:-1]
    if (current is not None and len(current.uses) > 1) or is_bundled(name, tool_input):
        return "batched", 0
    if prior and any(
        u.denied and u.name == name and u.tool_input == tool_input for u in prior[-1].uses
    ):
        return "retry", 0
    run = 0
    for response in reversed(prior):
        if any(u.denied for u in response.uses):
            break
        if is_single_read(response):
            run += 1
        else:
            break
    return ("deny" if run >= run_needed else "short_run"), run


def _env_number(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def decide(data: dict[str, Any], call: hookkit.Call | None = None) -> tuple[str, int]:
    call = call if call is not None else hookkit.Call(data)
    raw_path = data.get("transcript_path")
    if not raw_path or not os.path.exists(raw_path):
        return "no_transcript", 0
    name = str(data.get("tool_name") or "")
    tool_input = data.get("tool_input") or {}
    tool_use_id = data.get("tool_use_id")
    run_needed = int(_env_number("SERIAL_READ_RUN", DEFAULT_RUN))
    if run_needed <= 0:
        return "off", 0
    verdict, run = judge(responses_since_prompt(call.records()), tool_use_id, name, tool_input, run_needed)
    deadline = time.monotonic() + _env_number("SERIAL_READ_SIBLING_WAIT_SEC", DEFAULT_SIBLING_WAIT_SEC)
    while verdict == "deny" and time.monotonic() < deadline:
        time.sleep(_POLL_SEC)
        verdict, run = judge(
            responses_since_prompt(call.records(fresh=True)), tool_use_id, name, tool_input, run_needed,
        )
    return verdict, run


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    verdict, run = decide(call.data, call)
    if verdict != "deny":
        return None
    return hookkit.GuardResult(
        deny=build_reason(run, delegation_enabled() and not main_direct.enabled()),
        rule_id="serial_read_run",
        match=f"count={run} limit={int(_env_number('SERIAL_READ_RUN', DEFAULT_RUN))}",
    )


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
