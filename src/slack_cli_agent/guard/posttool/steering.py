"""PostToolUse hook: hands the model messages that reached its thread mid-turn.

Reads the running job's steering inbox (SCA_STEERING_INBOX) and returns the
unconsumed entries as ``additionalContext``, so the model sees them at the next
tool-call boundary instead of one turn later. Never fails the tool call.

Not injected for a subagent's tool call (hook input carries agent_id), for a
tier that may not be steered, or once the worker sealed the inbox.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import steering
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import steering

HOOK_SCRIPT = Path(__file__).resolve()
TIER_ENV = "TURN_TIER"


def context_for(data: object, env: dict[str, str] | os._Environ[str]) -> str:
    if not isinstance(data, dict) or data.get("agent_id"):
        return ""
    if (env.get(TIER_ENV) or "") not in steering.ELIGIBLE_TIERS:
        return ""
    raw = (env.get(steering.INBOX_ENV) or "").strip()
    if not raw:
        return ""
    return steering.take(Path(raw))


def main() -> int:
    try:
        text = context_for(json.load(sys.stdin), os.environ)
    except (OSError, ValueError):
        return 0
    if text:
        print(json.dumps({
            "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text},
        }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
