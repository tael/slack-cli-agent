"""State files are replaced whole, so a crash mid-write never leaves half a file."""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from slack_cli_agent.engine.transcript import BlockedToolCall
from slack_cli_agent.observability.blocked_selfheal import BlockedToolSelfHeal, HealOutcome
from slack_cli_agent.reliability.bootrecord import BootRecord, write_boot_record
from slack_cli_agent.reliability.pending_report import PendingReportStore, PendingWorkMarker
from slack_cli_agent.reliability.pidfile import PidFile
from slack_cli_agent.reliability.restart import ApplyRequestWriter
from slack_cli_agent.storage import atomic_file
from slack_cli_agent.storage.atomic_file import file_lock, write_text_atomic


@pytest.fixture
def replace_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(src: object, dst: object) -> None:
        raise OSError("디스크 가득 참")

    monkeypatch.setattr(atomic_file.os, "replace", boom)


def _leftovers(directory: Path, keep: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p != keep)


class TestWriteTextAtomic:
    def test_writes_the_content_and_leaves_no_temp_file(self, tmp_path: Path) -> None:
        target = tmp_path / "sub" / "state.json"
        write_text_atomic(target, "새 내용")

        assert target.read_text(encoding="utf-8") == "새 내용"
        assert _leftovers(target.parent, target) == []

    def test_original_file_stays_if_replacement_fails(self, tmp_path: Path, replace_fails: None) -> None:
        target = tmp_path / "state.json"
        target.write_text("원래", encoding="utf-8")

        with pytest.raises(OSError):
            write_text_atomic(target, "새 내용")

        assert target.read_text(encoding="utf-8") == "원래"
        assert _leftovers(tmp_path, target) == []

    def test_even_with_concurrent_writes_one_sides_content_remains_intact(self, tmp_path: Path) -> None:
        target = tmp_path / "state.json"
        bodies = [str(i) * 50_000 for i in range(8)]
        threads = [threading.Thread(target=write_text_atomic, args=(target, b)) for b in bodies]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert target.read_text(encoding="utf-8") in bodies


@pytest.fixture
def umask_022() -> Iterator[int]:
    old = os.umask(0o022)
    try:
        yield 0o022
    finally:
        os.umask(old)


class TestWriteTextAtomicMode:
    def test_default_mode_stays_owner_only(self, tmp_path: Path, umask_022: int) -> None:
        target = tmp_path / "state.json"
        write_text_atomic(target, "x")
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    def test_mode_0o666_follows_the_umask_like_write_text(self, tmp_path: Path, umask_022: int) -> None:
        target = tmp_path / "state.json"
        write_text_atomic(target, "x", mode=0o666)
        assert stat.S_IMODE(target.stat().st_mode) == 0o666 & ~umask_022

    def test_without_parents_a_missing_directory_fails_and_leaves_nothing(self, tmp_path: Path) -> None:
        target = tmp_path / "missing" / "state.json"
        with pytest.raises(FileNotFoundError):
            write_text_atomic(target, "x", parents=False)
        assert list(tmp_path.iterdir()) == []


class TestFileLock:
    def test_lock_on_the_same_path_is_held_by_one_at_a_time(self, tmp_path: Path) -> None:
        target = tmp_path / "state.json"
        inside: list[int] = []
        overlap: list[bool] = []

        def hold() -> None:
            with file_lock(target):
                inside.append(1)
                overlap.append(len(inside) > 1)
                time.sleep(0.05)
                inside.pop()

        threads = [threading.Thread(target=hold) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert overlap == [False] * 4


class TestSitesAreAtomic:
    """Each site keeps the old file when the replace step fails."""

    def test_a_report_left_behind(self, tmp_path: Path, replace_fails: None) -> None:
        path = tmp_path / "pending.json"
        path.write_text("원래", encoding="utf-8")
        PendingReportStore(path=path, sender=lambda text: None).save("새 보고")
        assert path.read_text(encoding="utf-8") == "원래"

    def test_in_progress_marker(self, tmp_path: Path, replace_fails: None) -> None:
        path = tmp_path / "work.json"
        path.write_text("원래", encoding="utf-8")
        PendingWorkMarker(path=path).start("작업")
        assert path.read_text(encoding="utf-8") == "원래"

    def test_apply_request(self, tmp_path: Path, replace_fails: None) -> None:
        path = tmp_path / "apply.request"
        path.write_text("원래", encoding="utf-8")
        with pytest.raises(OSError):
            ApplyRequestWriter(path=path).write()
        assert path.read_text(encoding="utf-8") == "원래"

    def test_pid_file(self, tmp_path: Path, replace_fails: None) -> None:
        path = tmp_path / "worker.pid"
        path.write_text("원래", encoding="utf-8")
        with pytest.raises(OSError), PidFile(path):
            pass
        assert path.read_text(encoding="utf-8") == "원래"

    def test_boot_record(self, tmp_path: Path, replace_fails: None) -> None:
        path = tmp_path / "boot.json"
        path.write_text("원래", encoding="utf-8")
        with pytest.raises(OSError):
            write_boot_record(path, BootRecord(pid=1, started_at=0.0))
        assert path.read_text(encoding="utf-8") == "원래"

    def test_block_notification_state(self, tmp_path: Path, replace_fails: None) -> None:
        path = tmp_path / "state.json"
        path.write_text("{}", encoding="utf-8")
        _selfheal(path, lambda ch, ts, text, rich: "1.0").handle(
            [_blocked()], origin_channel="C1", origin_ts="9.9",
        )
        assert path.read_text(encoding="utf-8") == "{}"


def _blocked() -> BlockedToolCall:
    return BlockedToolCall(tool="Write", tool_input={"command": "x"},
                           reason="requested permissions to use Write", resolved=False)


def _selfheal(path: Path, post) -> BlockedToolSelfHeal:
    return BlockedToolSelfHeal(
        troubleshoot_channel="C-TROUBLE", post=post,
        permalink=lambda ch, ts: "", channel_name=lambda ch: "원채널",
        heal=lambda prompt: HealOutcome("고침"), state_path=path, now=lambda: 1000.0,
    )


def test_even_if_the_same_block_arrives_concurrently_there_is_one_new_notification(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    parents: list[str] = []
    lock = threading.Lock()

    def post(channel: str, thread_ts: str, text: str, rich: bool) -> str:
        if thread_ts:
            return thread_ts
        time.sleep(0.1)
        with lock:
            parents.append(text)
            return f"{len(parents)}.0"

    threads = [
        threading.Thread(
            target=_selfheal(path, post).handle,
            args=([_blocked()],), kwargs={"origin_channel": "C1", "origin_ts": "9.9"},
        )
        for _ in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(parents) == 1
    state = json.loads(path.read_text(encoding="utf-8"))
    assert [entry["count"] for entry in state.values()] == [3]
