"""UserPromptSubmit hook: the lines a request gets beside it before the model reads it.

- the open items the previous answer left (guard/pending_ledger), on an owner turn
- the note that a short message is feedback, not work (guard/short_call)

Never fails the prompt -- every path ends in exit 0.
"""

from __future__ import annotations

import contextlib
import json
import sys
from collections.abc import Callable
from pathlib import Path

try:
    from slack_cli_agent.guard import pending_ledger, short_call
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from slack_cli_agent.guard import pending_ledger, short_call

HOOK_SCRIPT = Path(__file__).resolve()


def _part(render: Callable[[], str]) -> str:
    with contextlib.suppress(Exception):  # one part failing leaves the other
        return render()
    return ""


def main(argv: list[str]) -> int:
    with contextlib.suppress(Exception):  # never fail the prompt
        data = json.load(sys.stdin)
        parts = (_part(lambda: pending_ledger.prompt_context(data)), _part(short_call.context))
        context = "\n\n".join(p for p in parts if p)
        if context:
            print(json.dumps({
                "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context},
            }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
