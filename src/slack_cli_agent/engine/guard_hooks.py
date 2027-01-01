"""Engine-default hook registration: the settings fragment every claude turn gets."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any

from ..guard import finish_hook, prompt_start
from ..guard.posttool import (
    cap_notice,
    circuit_record,
    lost_worker_report,
    output_cap,
    parallel_nudge,
    slow_subagent,
    steering,
)
from ..guard.pretool import dispatch, engine_hook


def _hook_command(script: Path) -> str:
    """``<sys.executable> <script>`` as one shell-quoted command string, the
    same shape progress_hook_settings() builds for its own hook."""
    return " ".join(shlex.quote(part) for part in (sys.executable, str(script)))


#: Seconds Claude Code gives the guard dispatcher. The guards run one after
#: another in it.
GUARD_DISPATCH_TIMEOUT_SEC = 60

#: Seconds Claude Code gives the finish-review Stop hook (claim verifier and
#: judges run in it). The interactive driver derives its wait for the hook's
#: verdict from this value. Kept at Claude Code's own command-hook default so
#: naming it explicitly does not cut short a long review.
FINISH_HOOK_TIMEOUT_SEC = 600

#: Engine-default hooks. Every PreToolUse guard runs inside one dispatcher
#: process (guard/pretool/dispatch, the order is dispatch.ORDER). Unlike
#: progress_hook_settings() this fragment does not vary per request, so it is
#: built once at import time rather than inside _settings_value().
_GUARD_HOOK_SETTINGS: dict[str, Any] = {
    "hooks": {
        "PreToolUse": [
            {
                "matcher": "*",
                "hooks": [{
                    "type": "command",
                    "command": _hook_command(dispatch.HOOK_SCRIPT),
                    "timeout": GUARD_DISPATCH_TIMEOUT_SEC,
                }],
            },
        ],
        "PostToolUse": [
            {
                "matcher": "*",
                "hooks": [
                    # Never blocks; only reminds the model to batch independent lookups
                    # after a run of single read-only calls (guard/posttool/parallel_nudge).
                    {"type": "command", "command": _hook_command(parallel_nudge.HOOK_SCRIPT)},
                    # Saves a result over 20000 chars to a file and shows its head
                    # plus the path (guard/posttool/output_cap).
                    {"type": "command", "command": _hook_command(output_cap.HOOK_SCRIPT)},
                    # Records a subagent call over the time limit
                    # (guard/posttool/slow_subagent).
                    {"type": "command", "command": _hook_command(slow_subagent.HOOK_SCRIPT)},
                    # Hands the model messages that reached its thread mid-turn
                    # (guard/posttool/steering).
                    {"type": "command", "command": _hook_command(steering.HOOK_SCRIPT)},
                    # Tells the main a cap is reached before it writes a call
                    # that would be refused, and a worker that the main is out
                    # of time (guard/posttool/cap_notice).
                    {"type": "command", "command": _hook_command(cap_notice.HOOK_SCRIPT)},
                    # Closes the cooldown of a tool or host that answered
                    # (guard/posttool/circuit_record).
                    {"type": "command", "command": _hook_command(circuit_record.HOOK_SCRIPT)},
                ],
            },
            {
                # Hands the main the reports of workers its script did not await
                # (guard/posttool/lost_worker_report).
                "matcher": lost_worker_report.SCRIPT_TOOL,
                "hooks": [{"type": "command", "command": _hook_command(lost_worker_report.HOOK_SCRIPT)}],
            },
        ],
        # Counts 429s and timeouts toward that cooldown; a failed call never
        # reaches PostToolUse.
        "PostToolUseFailure": [
            {
                "matcher": "*",
                "hooks": [
                    {"type": "command", "command": _hook_command(circuit_record.HOOK_SCRIPT)},
                    {"type": "command", "command": _hook_command(cap_notice.HOOK_SCRIPT)},
                ],
            },
        ],
        "Stop": [
            {
                "matcher": "*",
                "hooks": [{
                    "type": "command",
                    "command": _hook_command(finish_hook.HOOK_SCRIPT),
                    "timeout": FINISH_HOOK_TIMEOUT_SEC,
                }],
            },
        ],
        # Puts the previous answer's open items and the short-turn note beside the
        # request (guard/prompt_start).
        "UserPromptSubmit": [
            {"hooks": [{"type": "command", "command": _hook_command(prompt_start.HOOK_SCRIPT), "timeout": 45}]},
        ],
    }
}


def guard_hook_settings() -> dict[str, Any]:
    """The settings fragment registering the engine built-in hooks: the
    PreToolUse guard dispatcher (guard/pretool/dispatch.py), the prompt start
    hook (guard/prompt_start.py, UserPromptSubmit), the PostToolUse hooks
    (guard/posttool, one of them also on PostToolUseFailure) and the finish-review Stop hook (guard/finish_hook.py).

    Unlike progress_hook_settings(), nothing here is per-request: every
    turn on this engine gets the same guards and the same Stop hook
    with zero profile configuration, which is the point of landing them as
    engine defaults rather than per-bot hook setup
    (ownership.md). Returns the same (new) dict each call so a caller
    merging it in can't accidentally mutate the shared fragment.
    """
    fragment: dict[str, Any] = json.loads(json.dumps(_GUARD_HOOK_SETTINGS))
    return fragment


#: Name of the hook group this engine layer owns in agy's hooks.json. Only this
#: key is replaced when the file is written, so hooks added another way stay.
AGY_HOOK_GROUP = "sca-guards"

#: codex flag that runs hooks without a persisted review. Without it codex
#: skips a hook it has not been shown, silently, and the guards never run.
CODEX_HOOK_TRUST_FLAG = "--dangerously-bypass-hook-trust"


def _engine_hook_command() -> str:
    return _hook_command(engine_hook.HOOK_SCRIPT)


def codex_hook_args() -> list[str]:
    """`codex exec` arguments registering the PreToolUse guards for one turn.

    The hook rides on `-c` as an inline TOML value, so no file under the bot's
    codex home changes. The trust flag is what lets codex run it unreviewed."""
    command = json.dumps(_engine_hook_command())
    inline = (
        'hooks.PreToolUse=[{matcher="*",hooks=[{type="command",'
        f"command={command},timeout={GUARD_DISPATCH_TIMEOUT_SEC}}}]}}]"
    )
    return [CODEX_HOOK_TRUST_FLAG, "-c", inline]


def agy_hook_group() -> dict[str, Any]:
    """The `.agents/hooks.json` entry registering the PreToolUse guards for agy."""
    return {
        "PreToolUse": [{
            "matcher": "*",
            "hooks": [{
                "type": "command",
                "command": _engine_hook_command(),
                "timeout": GUARD_DISPATCH_TIMEOUT_SEC,
            }],
        }],
    }
