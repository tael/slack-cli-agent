"""Grades the tool-call guards of a source tree against a fixed set of tasks.

    tools/fixed_eval.py --src <repo>/src [--tasks FILE]

Each task is one tool call with the verdict it must get. The tree under judgement
runs only in a child process per task, with an empty home and state directory, so
the grading stays here. tools/checks.sh runs the copy of this file and its tasks
taken from the base commit. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from slack_cli_agent.core.jsonl import jsonl_lines

TASKS = Path(__file__).resolve().with_name("fixed_tasks.jsonl")
DISPATCH = "slack_cli_agent.guard.pretool.dispatch"
TIMEOUT_SEC = 60


def load_tasks(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in jsonl_lines(path.read_text(encoding="utf-8")) if line.strip()]


def verdict(task: dict[str, Any], src: Path) -> str:
    """"deny", "allow", or "error" when the hook did not answer properly."""
    with tempfile.TemporaryDirectory() as root:
        home, state = Path(root, "home"), Path(root, "state")
        home.mkdir()
        state.mkdir()
        env = {
            "PATH": os.environ.get("PATH", os.defpath), "HOME": str(home), "TMPDIR": root,
            "SCA_STATE_DIR": str(state), "PYTHONPATH": str(src),
        }
        payload = {
            "session_id": f"fixed-eval-{task['id']}", "cwd": str(home),
            "tool_name": task["tool_name"], "tool_input": task["tool_input"],
        }
        try:
            done = subprocess.run(
                [sys.executable, "-m", DISPATCH], input=json.dumps(payload), env=env, cwd=home,
                capture_output=True, text=True, timeout=TIMEOUT_SEC,
            )
            if done.returncode != 0:
                return "error"
            reply = json.loads(done.stdout) if done.stdout.strip() else {}
            return "deny" if reply.get("hookSpecificOutput", {}).get("permissionDecision") == "deny" else "allow"
        except (subprocess.TimeoutExpired, ValueError, AttributeError):
            return "error"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--src", type=Path, required=True)
    parser.add_argument("--tasks", type=Path, default=TASKS)
    args = parser.parse_args(argv)
    src = args.src.resolve()
    tasks = load_tasks(args.tasks)
    if not tasks or not (src / "slack_cli_agent").is_dir():
        print("실패 : 고정 과제나 대상 소스가 없음")
        return 1
    with ThreadPoolExecutor(max_workers=4) as pool:
        got = list(pool.map(lambda task: verdict(task, src), tasks))
    wrong = [(task, seen) for task, seen in zip(tasks, got, strict=True) if seen != task["expect"]]
    for task, seen in wrong:
        print(f"불일치 {task['id']} : 기대 {task['expect']}, 결과 {seen}")
    print(f"고정 과제 {len(tasks) - len(wrong)}/{len(tasks)} 통과")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
