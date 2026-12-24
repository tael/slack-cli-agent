"""An engine that cannot read the bot token queues a file, and the bot posts it with the answer."""

from __future__ import annotations

import getpass
import os
import pwd
import runpy
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pipeline_builders import build_pipeline, make_ctx, ok_response

from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.engine.environment import (
    ClaudeEnvironmentPolicy,
    CodexEnvironmentPolicy,
    GeminiEnvironmentPolicy,
)
from slack_cli_agent.engine.shared_skills import SHARED_SKILLS_DIR
from slack_cli_agent.observability.audit import IncidentKind
from slack_cli_agent.slack.generated_images import (
    NOTICE_FILE_UPLOAD_FAILED,
    ImageUpload,
    SlackGeneratedImagePoster,
)
from slack_cli_agent.slack.upload_outbox import PARTIAL_SUFFIX, UPLOAD_OUTBOX_ENV, UploadOutbox

SCRIPT = SHARED_SKILLS_DIR / "slack-upload" / "scripts" / "slackupload.py"
KEY = ("C1", "1700000001.000100")


def _outbox(tmp_path: Path) -> UploadOutbox:
    return UploadOutbox(tmp_path / "upload-outbox", getpass.getuser())


def _opened(outbox: UploadOutbox) -> Path:
    directory = outbox.open(KEY)
    assert directory is not None
    return directory


@pytest.fixture
def run_script(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Runs the shipped script in this process; a refusal raises SystemExit with its message."""

    def run(directory: Path, *args: str) -> None:
        monkeypatch.delenv("SCA_STATE_DIR", raising=False)
        monkeypatch.setenv(UPLOAD_OUTBOX_ENV, str(directory))
        monkeypatch.setenv("TURN_ID", ":".join(KEY))
        monkeypatch.setattr(sys, "argv", [str(SCRIPT), *args])
        runpy.run_path(str(SCRIPT), run_name="__main__")

    return run


class TestOutbox:
    def test_claimed_copies_last_as_long_as_the_context(self, tmp_path: Path) -> None:
        outbox = _outbox(tmp_path)
        (_opened(outbox) / "shot.png").write_bytes(b"png")
        with outbox.claim(KEY) as files:
            assert [f.name for f in files] == ["shot.png"]
            assert files[0].read_bytes() == b"png"
        assert not files[0].exists()

    def test_other_turns_cannot_list_the_parent(self, tmp_path: Path) -> None:
        directory = _opened(_outbox(tmp_path))
        assert stat.S_IMODE(directory.parent.stat().st_mode) == 0o711
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700

    def test_links_fifos_directories_and_partial_copies_are_skipped(self, tmp_path: Path) -> None:
        secret = tmp_path / "credentials.json"
        secret.write_text("token", encoding="utf-8")
        outbox = _outbox(tmp_path)
        directory = _opened(outbox)
        (directory / "link.txt").symlink_to(secret)
        os.mkfifo(directory / "pipe")
        (directory / "sub").mkdir()
        (directory / f"half{PARTIAL_SUFFIX}").write_text("x", encoding="utf-8")
        with outbox.claim(KEY) as files:
            assert files == []

    def test_a_file_of_another_user_is_skipped(self, tmp_path: Path, monkeypatch: Any) -> None:
        outbox = _outbox(tmp_path)
        (_opened(outbox) / "hardlink.txt").write_text("token", encoding="utf-8")
        entry = pwd.getpwuid(os.getuid())
        other = pwd.struct_passwd((*entry[:2], entry.pw_uid + 1, *entry[3:]))
        monkeypatch.setattr(pwd, "getpwnam", lambda _name: other)
        with outbox.claim(KEY) as files:
            assert files == []

    def test_reopening_a_turn_drops_the_earlier_attempt(self, tmp_path: Path) -> None:
        outbox = _outbox(tmp_path)
        first = _opened(outbox)
        (first / "old.txt").write_text("x", encoding="utf-8")
        _opened(outbox)
        assert not first.exists()
        with outbox.claim(KEY) as files:
            assert files == []

    def test_a_directory_left_by_a_dead_process_is_removed(self, tmp_path: Path) -> None:
        stale = tmp_path / "upload-outbox" / "turn-old"
        stale.mkdir(parents=True)
        os.utime(stale, (1.0, 1.0))
        _opened(_outbox(tmp_path))
        assert not stale.exists()

    def test_a_linked_root_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "elsewhere").mkdir()
        (tmp_path / "upload-outbox").symlink_to(tmp_path / "elsewhere")
        assert _outbox(tmp_path).open(KEY) is None


class TestScript:
    def test_file_is_queued_without_credentials(self, tmp_path: Path, run_script: Callable[..., None]) -> None:
        source = tmp_path / "shot.png"
        source.write_bytes(b"png")
        outbox = _outbox(tmp_path)
        directory = _opened(outbox)
        for _ in range(2):
            run_script(directory, str(source), "--channel", KEY[0], "--thread", "1.0")
        with outbox.claim(KEY) as files:
            assert [f.read_bytes() for f in files] == [b"png"]

    def test_same_name_with_other_content_is_kept_apart(
        self, tmp_path: Path, run_script: Callable[..., None],
    ) -> None:
        source = tmp_path / "shot.png"
        directory = _opened(_outbox(tmp_path))
        for content in (b"one", b"two"):
            source.write_bytes(content)
            run_script(directory, str(source))
        assert {f.name: f.read_bytes() for f in directory.iterdir()} == {"shot.png": b"one", "shot-2.png": b"two"}

    def test_another_channel_is_refused(self, tmp_path: Path, run_script: Callable[..., None]) -> None:
        source = tmp_path / "shot.png"
        source.write_bytes(b"png")
        directory = _opened(_outbox(tmp_path))
        with pytest.raises(SystemExit, match="스레드"):
            run_script(directory, str(source), "--channel", "C2")
        assert list(directory.iterdir()) == []

    def test_check_queues_nothing(self, tmp_path: Path, run_script: Callable[..., None]) -> None:
        source = tmp_path / "shot.png"
        source.write_bytes(b"png")
        directory = _opened(_outbox(tmp_path))
        run_script(directory, str(source), "--check")
        assert list(directory.iterdir()) == []


def test_every_engine_passes_the_directory_on() -> None:
    source = {UPLOAD_OUTBOX_ENV: "/x"}
    for policy in (ClaudeEnvironmentPolicy, CodexEnvironmentPolicy, GeminiEnvironmentPolicy):
        assert policy("bot").build(source)[UPLOAD_OUTBOX_ENV] == "/x"


class RecordingClient:
    def __init__(self) -> None:
        self.posted: list[tuple[str, str, list[bytes]]] = []

    def files_upload_v2(self, **kwargs: Any) -> dict[str, Any]:
        contents = [Path(u["file"]).read_bytes() for u in kwargs["file_uploads"]]
        self.posted.append((kwargs["channel"], kwargs["thread_ts"], contents))
        return {"files": []}


class FailingPoster:
    def pending(self, since: float, responses: Any) -> list[Path]:
        return []

    def upload(self, channel: str, thread_ts: str | None, images: Any, *, queued: bool = False) -> ImageUpload:
        assert queued
        return ImageUpload(ok=False, notice=NOTICE_FILE_UPLOAD_FAILED)


def _pipeline(outbox: UploadOutbox, poster: Any, response: EngineResponse) -> tuple[Any, dict[str, Any], list[Path]]:
    """A pipeline whose engine queues one file during the turn."""
    pipeline, parts = build_pipeline(responses=[response], generated_images=poster, upload_outbox=outbox)
    directories: list[Path] = []
    invoke: Callable[..., EngineResponse] = pipeline._invoker.invoke

    def engine(request: Any, *args: Any, **kwargs: Any) -> EngineResponse:
        directory = Path(request.engine_env[UPLOAD_OUTBOX_ENV])
        (directory / "shot.png").write_bytes(b"png")
        directories.append(directory)
        return invoke(request, *args, **kwargs)

    pipeline._invoker.invoke = engine
    return pipeline, parts, directories


class TestPipeline:
    def test_queued_file_goes_to_the_requesting_thread(self, tmp_path: Path) -> None:
        client = RecordingClient()
        records: list[dict[str, Any]] = []
        poster = SlackGeneratedImagePoster(client, lambda _e: None, audit=lambda **kw: records.append(kw))
        pipeline, parts, directories = _pipeline(_outbox(tmp_path), poster, ok_response("저장했습니다"))
        pipeline.handle(make_ctx(channel="C1", thread_ts="1700000001.000100"))
        assert client.posted == [("C1", "1700000001.000100", [b"png"])]
        assert parts["publisher"].posted[-1]["text"] == "저장했습니다"
        assert [r["kind"] for r in records] == [IncidentKind.QUEUED_UPLOAD_POSTED.value]
        assert not directories[0].exists()

    def test_failed_turn_posts_nothing_and_clears_the_queue(self, tmp_path: Path) -> None:
        client = RecordingClient()
        failed = EngineResponse(**{**ok_response("").__dict__, "ok": False})
        poster = SlackGeneratedImagePoster(client, lambda _e: None)
        pipeline, _, directories = _pipeline(_outbox(tmp_path), poster, failed)
        pipeline.handle(make_ctx())
        assert client.posted == []
        assert directories and not any(d.exists() for d in directories)

    def test_failed_upload_is_told_in_the_answer(self, tmp_path: Path) -> None:
        pipeline, parts, _ = _pipeline(_outbox(tmp_path), FailingPoster(), ok_response("저장했습니다"))
        pipeline.handle(make_ctx())
        assert parts["publisher"].posted[-1]["text"].endswith(NOTICE_FILE_UPLOAD_FAILED)
