#!/usr/bin/env python3
"""Opt-in real smoke run of InteractiveTransport on a captured owner-DM argv. Costs one short turn.

usage: interactive_turn_smoke.py CAPTURE_JSON PROMPT [--timeout SECONDS] [--shim-python PATH]
The token comes from ~/.shinji/claude-tokens/company. Not a pytest test.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from slack_cli_agent.engine.claude_interactive.transport import InteractiveTransport  # noqa: E402
from slack_cli_agent.engine.claude_result import result_event  # noqa: E402

CLAUDE_BINARY = str(Path.home() / ".local/bin/claude")
TOKEN_FILE = Path.home() / ".shinji/claude-tokens/company"
REDACTED = "<redacted>"


def build(capture: Path, prompt: str) -> tuple[list[str], dict[str, str], str, str]:
    data = json.loads(capture.read_text(encoding="utf-8"))
    argv = list(data["argv"])
    session_id = str(uuid.uuid4())
    argv[argv.index("--session-id") + 1] = session_id
    argv[argv.index("--") + 1] = prompt
    env = {key: value for key, value in data["env"].items() if value != REDACTED}
    env["CLAUDE_CODE_OAUTH_TOKEN"] = TOKEN_FILE.read_text(encoding="utf-8").strip()
    env["CLAUDE_ACCOUNT"] = "company"
    env["PYTHONPATH"] = str(SRC)
    env["TURN_DEADLINE"] = str(time.time() + 900)
    env["TURN_DEADLINE_MONO"] = str(time.monotonic() + 900)
    return [CLAUDE_BINARY, *argv], env, data["cwd"], session_id


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("capture")
    parser.add_argument("prompt")
    parser.add_argument("--timeout", type=float, default=420.0)
    parser.add_argument("--shim-python", default=sys.executable)
    args = parser.parse_args()
    cmd, env, cwd, session_id = build(Path(args.capture), args.prompt)
    transport = InteractiveTransport(shim_python=args.shim_python)
    started = time.monotonic()
    try:
        done = transport.run(cmd, cwd, args.timeout, env)
    except subprocess.TimeoutExpired:
        print(json.dumps({"timeout": True, "elapsed_s": round(time.monotonic() - started, 1)}))
        return 2
    elapsed = round(time.monotonic() - started, 1)
    payload = result_event(done.stdout)
    print(json.dumps({
        "elapsed_s": elapsed, "returncode": done.returncode, "session_id": session_id,
        "stderr": done.stderr[-300:], "result_event_found": payload is not None,
        "stdout": json.loads(done.stdout) if payload else done.stdout[-500:],
    }, ensure_ascii=False, indent=1))
    return 0 if payload is not None and not payload.get("is_error") else 1


if __name__ == "__main__":
    sys.exit(main())
