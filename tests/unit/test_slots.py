"""ConcurrencySlots: engine call cap shared by the worker and ingress processes."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import slack_cli_agent
from slack_cli_agent.core.slots import FileSlots, ThreadSlots

_SRC = str(Path(slack_cli_agent.__file__).resolve().parents[1])


class TestThreadSlots:
    def test_none_if_upper_bound_exceeded(self) -> None:
        slots = ThreadSlots(1)
        token = slots.acquire(timeout=0)
        assert token is not None
        assert slots.acquire(timeout=0) is None
        slots.release(token)
        assert slots.acquire(timeout=0) is not None


class TestFileSlots:
    def test_instances_sharing_a_directory_split_the_upper_bound(self, tmp_path: Path) -> None:
        a = FileSlots(tmp_path, 2)
        b = FileSlots(tmp_path, 2)
        first = a.acquire(timeout=0)
        second = b.acquire(timeout=0)
        assert first is not None and second is not None
        assert a.acquire(timeout=0) is None
        assert b.acquire(timeout=0) is None
        a.release(first)
        third = b.acquire(timeout=0)
        assert third is not None
        b.release(second)
        b.release(third)

    def test_a_slot_held_by_another_process_cannot_be_used_and_is_freed_when_that_process_ends(
        self, tmp_path: Path
    ) -> None:
        holder = subprocess.Popen(
            [sys.executable, "-c", textwrap.dedent(f"""
                import sys
                from pathlib import Path
                from slack_cli_agent.core.slots import FileSlots
                token = FileSlots(Path({str(tmp_path)!r}), 1).acquire(timeout=0)
                print("held" if token is not None else "none", flush=True)
                sys.stdin.readline()
            """)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            env={**os.environ, "PYTHONPATH": _SRC},
        )
        try:
            assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
            assert FileSlots(tmp_path, 1).acquire(timeout=0) is None
        finally:
            assert holder.stdin is not None
            holder.stdin.close()
            holder.wait(timeout=10)
            assert holder.stdout is not None
            holder.stdout.close()
        assert FileSlots(tmp_path, 1).acquire(timeout=0) is not None

    def test_none_if_no_slot_opens_within_the_standby_time(self, tmp_path: Path) -> None:
        clock = [0.0]
        slots = FileSlots(
            tmp_path, 1, clock=lambda: clock[0],
            sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        )
        held = slots.acquire(timeout=0)
        assert slots.acquire(timeout=1.0) is None
        assert clock[0] >= 1.0
        slots.release(held)
