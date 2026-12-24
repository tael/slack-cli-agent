"""PostToolUse and PostToolUseFailure hook for the planner subagent.

On a turn with the plan flow on that can delegate, the main session's
Agent(subagent_type="planner") result settles the request's plan: the reply
text is parsed and post-processed with plan_start.settle_plan, written to
``<transcript>.plan.json`` (source "agent"), and the plan block goes to the
main as additionalContext while the raw JSON in the tool output is replaced by
a short line. A failed or unusable call still ends the pending state, so the
gate (guard/pretool/plan_agent_gate) stops denying.

With SCA_PLAN_NOWAIT a worker may run before the prestarted plan is ready, so a
main-session worker result settles the open plan and carries its criteria
(plan_prestart.deliver_after_worker).

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import sys
import time
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import lite, plan_agent
    from slack_cli_agent.guard.delegation import AGENT_TOOLS
    from slack_cli_agent.guard.pretool import plan_gate
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import lite, plan_agent
    from slack_cli_agent.guard.delegation import AGENT_TOOLS
    from slack_cli_agent.guard.pretool import plan_gate

HOOK_SCRIPT = Path(__file__).resolve()

SOURCE = "agent"
DONE_TEXT = "계획을 받았다. 작업 순서는 따로 안내된다."
FAILED_TEXT = "계획을 받지 못했다. 요청을 그대로 보고 진행한다."
FAILURE_STATUS = "error:agent"
EVENT_FAILURE = "PostToolUseFailure"
#: Plan-file keys the prestart hook and the gate's one planner retry leave on the pending record;
#: the planner call's record keeps them.
NOTE_KEYS = ("prestart_status", "prestart_elapsed_sec", "replanned", "lite_promoted")


def _response_text(response: Any) -> str:
    content = response.get("content") if isinstance(response, dict) else None
    if isinstance(content, list) and content and isinstance(content[0], dict):
        return str(content[0].get("text") or "")
    return ""


def _replaced_output(response: Any, text: str) -> dict[str, Any] | None:
    if not (isinstance(response, dict) and isinstance(response.get("content"), list) and response["content"]):
        return None
    first = response["content"][0]
    if not isinstance(first, dict):
        return None
    return {**response, "content": [{**first, "text": text}, *response["content"][1:]]}


def _is_planner(data: dict[str, Any]) -> bool:
    return plan_agent.is_planner_call(str(data.get("tool_name") or ""), data.get("tool_input") or {})


def _pending_transcript(data: dict[str, Any]) -> str | None:
    """The transcript path when this is the main session's call and its
    request's plan is pending, or skipped by an earlier lookup."""
    if not plan_agent.agent_mode() or data.get("agent_id"):
        return None
    transcript = data.get("transcript_path")
    if not transcript:
        return None
    plan = plan_gate._read_plan(plan_gate.plan_path(transcript), time.time())
    return str(transcript) if plan is not None and plan.get("status") in ("pending", "skipped") else None


def write(transcript: str, record: dict[str, Any]) -> None:
    ps = plan_agent._plan_start()
    try:
        ps._write_json(ps.plan_path(transcript), record)
    finally:
        ps.prompt_path(transcript).unlink(missing_ok=True)
        ps.context_path(transcript).unlink(missing_ok=True)


def _elapsed(response: Any, started: float) -> float:
    millis = response.get("totalDurationMs") if isinstance(response, dict) else None
    if isinstance(millis, (int, float)) and millis >= 0:
        return round(millis / 1000, 1)
    return round(max(time.time() - started, 0.0), 1)


def build_record(
    transcript: str, status: str, plan: dict[str, Any] | None, source: str, fallback_request: str = "",
) -> dict[str, Any]:
    """The plan file record for a parsed plan, settled against the saved request."""
    ps = plan_agent._plan_start()
    record: dict[str, Any] = {"model": plan_agent.PLANNER_MODEL, "source": source}
    if plan is not None:
        found = plan_agent.planner_input(transcript)
        request, context = (found.request, found.context) if found else (fallback_request, "")
        ps.settle_plan(
            plan, record, transcript=transcript, request=request, context=context,
            candidates=ps.workflow_candidates(), mode=ps.refine_mode(), intake=ps.intake_enabled(),
        )
        lite.settle_type(record, record, lite.current_request(request))
    return record


def _settle(transcript: str, data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """(status, record) from the planner's reply."""
    given = (data.get("tool_input") or {}).get("prompt")
    found = plan_agent.planner_input(transcript)
    # With the prestart on, the call may carry only the placeholder while the saved request stands in.
    placeholder_ok = plan_agent.prestart_enabled() and found is not None
    if not isinstance(given, str) or given.strip() == "" or (
        plan_agent.is_placeholder(given) and not placeholder_ok
    ):
        return "bad_input", {"model": plan_agent.PLANNER_MODEL, "source": SOURCE}
    status, plan = plan_agent.parse_text(_response_text(data.get("tool_response")))
    return status, build_record(transcript, status, plan, SOURCE, given)


def plan_context(transcript: str) -> str:
    verdict, context = plan_gate.decide({"transcript_path": transcript})
    return context if verdict == "inject" else ""


def _on_result(transcript: str, data: dict[str, Any]) -> dict[str, Any] | None:
    started = plan_gate._read_plan(plan_gate.plan_path(transcript), time.time()) or {}
    try:
        status, record = _settle(transcript, data)
    except Exception as exc:  # noqa: BLE001 - the plan file records the failure
        status, record = "error:" + type(exc).__name__, {"model": plan_agent.PLANNER_MODEL, "source": SOURCE}
    record["status"] = status
    record.update({key: started[key] for key in NOTE_KEYS if key in started})
    if "lite_promoted" in started:
        lite.keep_promoted(record, started["lite_promoted"])
    record["elapsed_sec"] = _elapsed(data.get("tool_response"), float(started.get("started_at") or time.time()))
    record["finished_at"] = time.time()
    write(transcript, record)
    context = plan_context(transcript) if status == "ok" else ""
    text = DONE_TEXT if status == "ok" else FAILED_TEXT
    out: dict[str, Any] = {"hookEventName": "PostToolUse"}
    if context:
        out["additionalContext"] = context
    if (replaced := _replaced_output(data.get("tool_response"), text)) is not None:
        out["updatedToolOutput"] = replaced
    return {"hookSpecificOutput": out} if len(out) > 1 else None


def _on_worker(transcript: str, data: dict[str, Any]) -> dict[str, Any] | None:
    if str(data.get("tool_name") or "") not in AGENT_TOOLS:
        return None
    if not (plan_agent.prestart_enabled() and plan_agent.nowait_enabled()):
        return None
    # By name and late: plan_prestart imports this module.
    context = importlib.import_module("slack_cli_agent.guard.plan_prestart").deliver_after_worker(transcript)
    if not context:
        return None
    event = EVENT_FAILURE if data.get("hook_event_name") == EVENT_FAILURE else "PostToolUse"
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}


def handle(data: dict[str, Any]) -> dict[str, Any] | None:
    """The hook reply for one payload, or None. Never raises."""
    with contextlib.suppress(Exception):
        transcript = _pending_transcript(data)
        if transcript is None:
            return None
        if not _is_planner(data):
            return _on_worker(transcript, data)
        if data.get("hook_event_name") == EVENT_FAILURE:
            started = plan_gate._read_plan(plan_gate.plan_path(transcript), time.time()) or {}
            write(transcript, {
                "status": FAILURE_STATUS, "model": plan_agent.PLANNER_MODEL, "source": SOURCE,
                "finished_at": time.time(), **{key: started[key] for key in NOTE_KEYS if key in started},
            })
            return None
        return _on_result(transcript, data)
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
