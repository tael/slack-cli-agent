"""PostToolUse and PostToolUseFailure hook: tell the main, or its worker, a cap is reached.

main_direct_guard refuses every call of a delegating turn once a cap is
reached, but the model cannot see the clock or the token count, so it learns
this only after writing the next call, which is then thrown away. The result
of the call that crossed the cap carries the notice instead. A long call
started just before the time cap is thrown away the same way, so results in
the last slice of that cap say how much is left.

A worker the main waits for cannot see that clock either, so its results
carry the time cap too. It is told to return, not refused: it may have to
finish a half-made edit first.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit
    from slack_cli_agent.guard.delegation import delegation_from_env
    from slack_cli_agent.guard.pretool import agent_cap, main_direct_guard, turn_budget
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit
    from slack_cli_agent.guard.delegation import delegation_from_env
    from slack_cli_agent.guard.pretool import agent_cap, main_direct_guard, turn_budget

HOOK_SCRIPT = Path(__file__).resolve()

NOTICE = (
    "[상한 도달] 이번 요청은 {cap} 상한({detail})에 도달했다. 다음 도구 호출은 거부되고 작성한 내용은 버려진다. "
    "도구를 더 부르지 말고 지금까지 확보한 근거만으로 최종 답을 바로 쓴다. 확인하지 못한 부분은 답에 미확인으로 적는다."
)

CLOSING_NOTICE = (
    "[상한 임박] 이번 요청은 경과 시간 상한 {cap}초까지 {left}초 남았다. 상한이 지난 뒤에 낸 도구 호출은 거부되고 "
    "작성한 내용은 버려진다. 새 작업자 호출은 지금부터 거부된다. 남은 시간에 다 쓰지 못할 긴 파일 쓰기나 긴 명령은 "
    "시작하지 말고, 짧은 호출만 하거나 "
    "지금까지 확보한 근거로 답을 쓴다."
)

WORKER_NOTICE = (
    "[상한 도달] 호출한 쪽의 요청이 경과 시간 상한 {cap}초를 {over}초 넘겼고, "
    "이 작업자의 반환을 기다리느라 답을 못 쓰고 있다. "
    "새 확인이나 조사를 시작하지 말고 바로 반환한다. 반쯤 고친 파일이나 켜 둔 프로세스를 정리하는 호출만 더 한다. "
    "끝내지 못한 일과 확인하지 못한 것은 반환에 남은 작업으로 적는다."
)

WORKER_CLOSING_NOTICE = (
    "[상한 임박] 호출한 쪽의 요청이 경과 시간 상한 {cap}초까지 {left}초 남았고, 이 작업자의 반환을 기다리고 있다. "
    "그 안에 끝나지 않을 명령이나 새 조사는 시작하지 말고, 하던 수정만 마무리해 반환한다. "
    "끝내지 못한 일과 확인하지 못한 것은 반환에 남은 작업으로 적는다."
)


def _for_worker(call: hookkit.Call) -> str:
    # With background tasks on, the main may not be waiting for this worker.
    found = None if turn_budget.background_enabled(call.env) else agent_cap.request_time_left(call)
    if found is None:
        return ""
    left, cap = found
    if left < 0:
        return WORKER_NOTICE.format(cap=cap, over=math.ceil(-left))
    if left <= agent_cap.finish_reserve(cap):
        return WORKER_CLOSING_NOTICE.format(cap=cap, left=math.ceil(left))
    return ""


def _closing(call: hookkit.Call) -> str:
    found = agent_cap.time_left(call)
    if found is None:
        return ""
    left, cap = found
    return f"{CLOSING_NOTICE.format(left=left, cap=cap)} {agent_cap.CONTINUE_NOTE}"


def context_for(data: Mapping[str, Any], env: Mapping[str, str]) -> str:
    """The notice when the main's next call would be refused, or could be, for a cap,
    or when a worker holds the main up past the time cap; else empty."""
    if not delegation_from_env(dict(env)) or any(env.get(name) for name in main_direct_guard.NESTED_ENVS):
        return ""
    # Without the id of this call, it counts as spent, as it will for the next one.
    call = hookkit.Call({key: value for key, value in data.items() if key != "tool_use_id"}, env)
    if call.data.get("agent_id"):
        return _for_worker(call)
    capped = agent_cap.reached(call)
    if capped is None:
        return _closing(call)
    cap, detail, in_reserve, _ = capped
    text = NOTICE.format(cap=cap, detail=detail)
    return text if in_reserve else f"{text} {agent_cap.CONTINUE_NOTE}"


def main() -> int:
    with contextlib.suppress(Exception):
        data = json.load(sys.stdin)
        text = context_for(data, os.environ)
        if text:
            print(json.dumps({
                "hookSpecificOutput": {
                    "hookEventName": data.get("hook_event_name") or "PostToolUse",
                    "additionalContext": text,
                },
            }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
