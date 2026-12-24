"""PreToolUse guard: the vault worker runs only when the request asks to save.

A concept question is answered from lookups. Writing a knowledge note in the
same turn adds worker calls to the critical path of the reply, so the note
waits for an explicit save request in the current utterance.

Judged: an Agent call whose subagent_type is `vault` while the current request
holds no save wording. Everything else passes, and so does a call whose
request cannot be read from the transcript. The verdict follows
SCA_VAULT_WRITE_GUARD_MODE: shadow (default) only logs, warn adds context,
block denies.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import re
import sys
import time
from collections.abc import Mapping
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit, request_text
    from slack_cli_agent.guard.delegation import AGENT_TOOLS
    from slack_cli_agent.guard.hookkit import request_records
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, request_text
    from slack_cli_agent.guard.delegation import AGENT_TOOLS
    from slack_cli_agent.guard.hookkit import request_records

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "vault_write_guard"

MARKER = "[볼트 저장 요청 없음]"
VAULT_WORKER = "vault"

#: Wording that asks for a note to be written: a verb of saving, or a
#: note/vault noun followed closely by a writing verb.
_SAVE = re.compile(
    r"(저장|기록|메모|적어|남겨|남기)\s*(해|하|좀|줘|부탁|바|ㄱ)"
    r"|(노트|볼트|vault|옵시디언|obsidian|지식)\S{0,4}\s*.{0,12}(저장|작성|써|쓰|추가|정리|만들|갱신|업데이트|반영|올려)",
    re.IGNORECASE,
)

REASON = (
    MARKER + " 이번 요청에 노트로 저장하라는 말이 없다. 개념 질문은 vault 작업자를 부르지 않고 조회 결과로 "
    "바로 답한다. 답 끝에 \"노트로 남길까요\" 한 줄만 붙이고, 저장 요청이 오면 그때 vault 에 맡긴다."
)


MODE_ENV = "SCA_VAULT_WRITE_GUARD_MODE"
MODES = ("shadow", "warn", "block")
DEFAULT_MODE = "shadow"
LOG_UTTERANCE_CHARS = 80
LOG_PATTERN_CHARS = 80

WARN_CONTEXT = (
    MARKER + " 이번 요청에 노트로 저장하라는 말이 없는데 vault 작업자를 불렀다. 개념 질문은 조회 결과로 "
    "바로 답하고, 저장 요청이 오면 그때 vault 에 맡긴다."
)


def guard_mode(env: Mapping[str, str]) -> str:
    """Unset or unknown values fall back to the default, never to block."""
    value = (env.get(MODE_ENV) or "").strip().lower()
    return value if value in MODES else DEFAULT_MODE


def _log_verdict(call: hookkit.Call, mode: str, matched: bool, request: str) -> None:
    hookkit.append_jsonl(
        hookkit.guard_log_path(call.env),
        {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "session": call.data.get("session_id"),
            "guard": NAME,
            "tool": call.tool_name,
            "decision": mode,
            "matched": matched,
            "pattern": _SAVE.pattern[:LOG_PATTERN_CHARS],
            "utterance": hookkit.mask_secrets(request)[:LOG_UTTERANCE_CHARS],
        },
    )


def wants_save(request: str) -> bool:
    return bool(_SAVE.search(request))


def current_request(call: hookkit.Call) -> str | None:
    """The current utterance of the last new request, or None when unreadable."""
    rows = hookkit.rows_since_request(request_records(call.records()))
    if not rows or not hookkit.is_human_input(rows[0]):
        return None
    content = hookkit.message_content(rows[0])
    if isinstance(content, list):
        content = next((b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"), "")
    return request_text.current_request(content) if isinstance(content, str) and content else None


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name not in AGENT_TOOLS or call.tool_input.get("subagent_type") != VAULT_WORKER:
        return None
    request = current_request(call)
    if request is None or wants_save(request):
        return None
    mode = guard_mode(call.env)
    if mode == "block":
        return hookkit.GuardResult(deny=REASON, rule_id="no_save_request", match=call.tool_name)
    _log_verdict(call, mode, True, request)
    if mode == "warn":
        return hookkit.GuardResult(context=WARN_CONTEXT, rule_id="no_save_request", match=call.tool_name)
    return None


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
