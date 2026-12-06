"""State files are replaced whole, so a crash mid-write never leaves half a file."""

from __future__ import annotations

import json
import threading
import time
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
    def test_내용을_쓰고_임시_파일을_남기지_않는다(self, tmp_path: Path) -> None:
        target = tmp_path / "sub" / "state.json"
        write_text_atomic(target, "새 내용")

        assert target.read_text(encoding="utf-8") == "새 내용"
        assert _leftovers(target.parent, target) == []

    def test_교체가_실패하면_원래_파일이_그대로다(self, tmp_path: Path, replace_fails: None) -> None:
        target = tmp_path / "state.json"
        target.write_text("원래", encoding="utf-8")

        with pytest.raises(OSError):
            write_text_atomic(target, "새 내용")

        assert target.read_text(encoding="utf-8") == "원래"
        assert _leftovers(tmp_path, target) == []

    def test_동시에_써도_한쪽_내용이_온전히_남는다(self, tmp_path: Path) -> None:
        target = tmp_path / "state.json"
        bodies = [str(i) * 50_000 for i in range(8)]
        threads = [threading.Thread(target=write_text_atomic, args=(target, b)) for b in bodies]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert target.read_text(encoding="utf-8") in bodies


class TestFileLock:
    def test_같은_경로의_잠금은_한_번에_하나만_잡힌다(self, tmp_path: Path) -> None:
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

    def test_남겨둔_보고(self, tmp_path: Path, replace_fails: None) -> None:
        path = tmp_path / "pending.json"
        path.write_text("원래", encoding="utf-8")
        PendingReportStore(path=path, sender=lambda text: None).save("새 보고")
        assert path.read_text(encoding="utf-8") == "원래"

    def test_진행_중_표식(self, tmp_path: Path, replace_fails: None) -> None:
        path = tmp_path / "work.json"
        path.write_text("원래", encoding="utf-8")
        PendingWorkMarker(path=path).start("작업")
        assert path.read_text(encoding="utf-8") == "원래"

    def test_적용_요청(self, tmp_path: Path, replace_fails: None) -> None:
        path = tmp_path / "apply.request"
        path.write_text("원래", encoding="utf-8")
        with pytest.raises(OSError):
            ApplyRequestWriter(path=path).write()
        assert path.read_text(encoding="utf-8") == "원래"

    def test_pid_파일(self, tmp_path: Path, replace_fails: None) -> None:
        path = tmp_path / "worker.pid"
        path.write_text("원래", encoding="utf-8")
        with pytest.raises(OSError), PidFile(path):
            pass
        assert path.read_text(encoding="utf-8") == "원래"

    def test_부팅_기록(self, tmp_path: Path, replace_fails: None) -> None:
        path = tmp_path / "boot.json"
        path.write_text("원래", encoding="utf-8")
        with pytest.raises(OSError):
            write_boot_record(path, BootRecord(pid=1, started_at=0.0))
        assert path.read_text(encoding="utf-8") == "원래"

    def test_차단_알림_상태(self, tmp_path: Path, replace_fails: None) -> None:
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


def test_동시에_같은_차단이_와도_새_알림은_하나다(tmp_path: Path) -> None:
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
