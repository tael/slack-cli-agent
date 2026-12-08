"""Child process script for integration tests.

A fully separate Python process started with `subprocess`; no objects are shared
with the parent. It takes only the DB file path, builds its own queue there, and
writes results to a JSON status file the parent polls.

pytest's home isolation (the sys.addaudithook in conftest.py) does not apply to
this separate interpreter, so this script does not import conftest.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src"
sys.path.insert(0, str(_SRC))

# sys.path must be set up before this import. This file runs as a separate process
# and gets no pytest path configuration.
from slack_cli_agent.jobs.queue import SqliteJobQueue  # noqa: E402
from slack_cli_agent.storage.database import Database  # noqa: E402


def _make_queue(db_path: str) -> SqliteJobQueue:
    database = Database(Path(db_path))
    database.migrate()
    return SqliteJobQueue(database)


def _write_status(status_path: str, payload: dict) -> None:
    Path(status_path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def claim_and_hold(db_path: str, worker_id: str, status_path: str) -> None:
    """Does not run the heartbeat thread: it imitates a crashed worker, so the process
    must stay alive until the parent sends SIGKILL.
    """
    queue = _make_queue(db_path)
    job = queue.claim_next(worker_id)
    _write_status(
        status_path,
        {"job_id": job.id if job is not None else None, "pid": os.getpid()},
    )
    while True:
        time.sleep(3600)


def claim_once(db_path: str, worker_id: str, status_path: str) -> None:
    queue = _make_queue(db_path)
    job = queue.claim_next(worker_id)
    _write_status(
        status_path,
        {"job_id": job.id if job is not None else None, "pid": os.getpid()},
    )


_ACTIONS = {
    "claim_and_hold": claim_and_hold,
    "claim_once": claim_once,
}


if __name__ == "__main__":
    action_name, *action_args = sys.argv[1:]
    action = _ACTIONS.get(action_name)
    if action is None:
        raise SystemExit(f"알 수 없는 동작: {action_name}")
    action(*action_args)
