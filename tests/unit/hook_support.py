"""Shared helpers for the hook script tests: run a hook as the engine does
and build transcript rows."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

#: This checkout's src, put first on PYTHONPATH so a hook subprocess imports
#: the code under test rather than another installed copy.
SRC_ROOT = Path(__file__).resolve().parents[2] / "src"

#: Removed from every hook subprocess; a test passes the values it means.
_DEADLINE_VARS = (
    "TURN_DEADLINE", "TURN_DEADLINE_MONO", "TURN_WRAPUP_SEC", "TURN_BUDGET_LOG",
    "POST_CHANNEL", "TURN_TIER", "ADVISOR_CHANNELS", "ADVISOR_ACTIVE", "ADVISOR_MODEL",
    "CODE_FIRST_CHANNELS",
    "RESTART_GUARD_LABELS", "RESTART_GUARD_MARKER",
    "SCA_FINISH_VERIFY", "SCA_FINISH_VERIFY_MODEL", "SCA_VERIFY_NESTED",
    "SCA_FINISH_VERIFY_MAX_BLOCKS", "SCA_FINISH_KNOWLEDGE_FILE",
    "SCA_PLAN_INTAKE_CHECK", "SCA_PLAN_CHECK_MAX_BLOCKS",
    "SLEEP_POLL_GUARD_LOG",
)


def run_hook(
    script: Path, payload: dict[str, Any], env: dict[str, str] | None = None
) -> tuple[dict[str, Any] | None, subprocess.CompletedProcess[str]]:
    full_env = dict(os.environ)
    full_env["PYTHONPATH"] = str(SRC_ROOT) + os.pathsep + full_env.get("PYTHONPATH", "")
    for key in _DEADLINE_VARS:
        full_env.pop(key, None)
    if env:
        full_env.update(env)
    proc = subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        env=full_env,
        timeout=15,
    )
    stdout = proc.stdout.strip()
    data = json.loads(stdout) if stdout else None
    return data, proc


def assistant_row(message_id: str, *uses: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "id": message_id,
            "content": [{"type": "tool_use", "name": n, "input": i} for n, i in uses],
        },
    }


def tool_result_row() -> dict[str, Any]:
    return {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}


def human_row(text: str = "조사해 줘") -> dict[str, Any]:
    return {"type": "user", "message": {"content": text}}
