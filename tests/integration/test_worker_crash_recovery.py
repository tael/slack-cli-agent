"""A job whose worker process died of SIGKILL is processed again.

Unit tests fake concurrency with doubles or in-process threads. Here real child processes share a real SQLite
file and are killed with SIGKILL. terminate() (SIGTERM) is not used because cleanup code could run and make
it a normal exit instead of a crash.

Slow, so marked `@pytest.mark.integration`; not excluded from the default run.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.jobs.heartbeat import WorkerHeartbeat
from slack_cli_agent.jobs.ports import JobStatus
from slack_cli_agent.jobs.queue import SqliteJobQueue
from slack_cli_agent.storage.database import Database

pytestmark = pytest.mark.integration

_SCRIPT = Path(__file__).with_name("_worker_script.py")
_CLAIM_TIMEOUT_SEC = 10.0
_PROC_EXIT_TIMEOUT_SEC = 10.0


def _ctx(ts: str, channel: str = "C_TEST") -> RequestContext:
    return RequestContext(channel=channel, user="U_TEST", ts=ts, thread_ts=ts, text="본문")


def _spawn_worker(action: str, db_path: Path, worker_id: str, status_path: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, str(_SCRIPT), action, str(db_path), worker_id, str(status_path)],
    )


def _wait_for_status(status_path: Path, timeout: float = _CLAIM_TIMEOUT_SEC) -> dict:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if status_path.exists():
            try:
                return json.loads(status_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                last_error = exc
        time.sleep(0.02)
    raise AssertionError(
        f"{timeout}초 안에 상태 파일이 생기지 않았다: {status_path} (마지막 오류: {last_error})"
    )


def _kill_and_wait(proc: subprocess.Popen, timeout: float = _PROC_EXIT_TIMEOUT_SEC) -> None:
    with suppress(ProcessLookupError):
        os.kill(proc.pid, signal.SIGKILL)
    proc.wait(timeout=timeout)


def _cleanup(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        with suppress(ProcessLookupError):
            os.kill(proc.pid, signal.SIGKILL)
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=_PROC_EXIT_TIMEOUT_SEC)


class TestCrashedWorkerJobIsReclaimed:
    def test_a_dead_workers_job_stays_running_and_is_picked_up_again_after_reclaim(self, tmp_path: Path) -> None:
        db_path = tmp_path / "state.db"
        database = Database(db_path)
        database.migrate()
        queue = SqliteJobQueue(database)
        queue.enqueue(_ctx("1.1"))

        status_path = tmp_path / "held.json"
        proc = _spawn_worker("claim_and_hold", db_path, "죽는워커", status_path)
        try:
            status = _wait_for_status(status_path)
            assert status["job_id"] == 1

            assert queue.counts() == {JobStatus.RUNNING.value: 1}

            _kill_and_wait(proc)

            assert queue.counts() == {JobStatus.RUNNING.value: 1}

            settings = RuntimeSettings(heartbeat_stale_sec=0, job_max_attempts=3)
            heartbeat = WorkerHeartbeat(queue, settings)
            result = heartbeat.reclaim_stale()

            assert [c.ts for c in result.requeued] == ["1.1"]
            assert queue.counts() == {JobStatus.QUEUED.value: 1}

            second = queue.claim_next("산워커")
            assert second is not None
            assert second.context.ts == "1.1"
            assert second.attempts == 2
        finally:
            _cleanup(proc)

    def test_not_reclaimed_anymore_when_retry_upper_bound_exceeded(self, tmp_path: Path) -> None:
        db_path = tmp_path / "state.db"
        database = Database(db_path)
        database.migrate()
        queue = SqliteJobQueue(database)
        queue.enqueue(_ctx("2.1"))

        status_path = tmp_path / "held.json"
        proc = _spawn_worker("claim_and_hold", db_path, "죽는워커", status_path)
        try:
            status = _wait_for_status(status_path)
            assert status["job_id"] is not None

            _kill_and_wait(proc)

            settings = RuntimeSettings(heartbeat_stale_sec=0, job_max_attempts=1)
            heartbeat = WorkerHeartbeat(queue, settings)
            result = heartbeat.reclaim_stale()

            # The claim already used the one allowed attempt, so the job goes
            # straight to FAILED instead of back to pending.
            assert result.requeued == []
            assert [c.ts for c in result.failed] == ["2.1"]
            assert queue.counts() == {JobStatus.FAILED.value: 1}

            assert queue.claim_next("또다른워커") is None

            again = heartbeat.reclaim_stale()
            assert again.total == 0
        finally:
            _cleanup(proc)


class TestConcurrentClaimAcrossProcesses:
    def test_even_if_two_processes_call_concurrently_only_one_process_picks_it_up(self, tmp_path: Path) -> None:
        db_path = tmp_path / "state.db"
        database = Database(db_path)
        database.migrate()
        queue = SqliteJobQueue(database)
        queue.enqueue(_ctx("3.1"))

        status_a = tmp_path / "status_a.json"
        status_b = tmp_path / "status_b.json"
        proc_a = _spawn_worker("claim_once", db_path, "워커A", status_a)
        proc_b = _spawn_worker("claim_once", db_path, "워커B", status_b)
        try:
            proc_a.wait(timeout=_PROC_EXIT_TIMEOUT_SEC)
            proc_b.wait(timeout=_PROC_EXIT_TIMEOUT_SEC)
            assert proc_a.returncode == 0
            assert proc_b.returncode == 0

            result_a = _wait_for_status(status_a, timeout=1.0)
            result_b = _wait_for_status(status_b, timeout=1.0)

            job_ids = {result_a["job_id"], result_b["job_id"]}
            assert job_ids == {1, None}

            assert queue.counts() == {JobStatus.RUNNING.value: 1}

            claimed_job = queue.claim_next("세번째워커")
            assert claimed_job is None  # a RUNNING job on that thread blocks the next one
        finally:
            _cleanup(proc_a)
            _cleanup(proc_b)
