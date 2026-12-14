"""PreToolUse guard: `slack-cli-agent profile get|set|restore` only on an owner turn.

The hook reads the engine process env, which the worker filled. An inline
assignment inside the command never reaches it, so a turn cannot claim to be
the owner's by writing the marker into the command.

Known miss: a script file written first and run later hides the command text
from this guard; the command itself still refuses a turn without the marker.

Never fails the tool call -- every path here ends in exit 0.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

from slack_cli_agent.core.owner_turn import is_owner_turn

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "profile_edit_guard"

MARKER = "[프로필 셀프 수정]"

REASON = (
    MARKER + " 프로필 옵션을 읽고 바꾸는 `slack-cli-agent profile` 명령은 오너 턴에서만 쓸 수 있다. "
    "이 턴은 오너 턴이 아니다."
)

#: The program name or module, then `profile`, then a subcommand. Quotes and
#: option words may sit between, so `sh -c '...'` bodies match too.
_PROFILE_COMMAND = re.compile(
    r"""slack[-_]cli[-_]agent\S*(?:\s+-\S+)*\s+['"]?profile['"]?\s+['"]?(?:get|set|restore)\b"""
)


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name != "Bash":
        return None
    command = str(call.tool_input.get("command") or "")
    if not _PROFILE_COMMAND.search(command) or is_owner_turn(call.env):
        return None
    return hookkit.GuardResult(deny=REASON, rule_id="not_owner_turn")


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
