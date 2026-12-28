from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.prompt.attachment_section import AttachmentSection
from slack_cli_agent.prompt.sections import CompositionContext
from slack_cli_agent.slack.attachments import AttachmentStore, DownloadResult
from slack_cli_agent.slack.transcribe import Transcriber, transcribe_files

STRANGER = Principal(user_id="U9", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)


def _engine(tmp_path: Path) -> Path:
    exe = tmp_path / "mlx_whisper"
    exe.write_text("#!/bin/sh\n")
    return exe


class _Runner:
    def __init__(self, text: str | None = "안녕 하세요  마메치", code: int = 0,
                 error: Exception | None = None, stderr: str = "") -> None:
        self.text, self.code, self.error, self.stderr = text, code, error, stderr
        self.calls: list[dict[str, Any]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append({"args": args, **kwargs})
        if self.error is not None:
            raise self.error
        out = Path(args[args.index("-o") + 1])
        name = args[args.index("--output-name") + 1]
        if self.code == 0 and self.text is not None:
            (out / f"{name}.txt").write_text(self.text)
        return subprocess.CompletedProcess(args, self.code, "", self.stderr)


def test_it_returns_the_dictated_text_with_whitespace_cleaned_up(tmp_path: Path) -> None:
    clip = tmp_path / "voice.m4a"
    clip.write_bytes(b"x")
    runner = _Runner()
    words, why = Transcriber(binary=_engine(tmp_path), runner=runner)(str(clip))
    assert (words, why) == ("안녕 하세요 마메치", "")
    call = runner.calls[0]
    assert "--language" in call["args"] and "ko" in call["args"]
    # A dot in the name makes mlx-whisper treat the tail as an extension and cut it off.
    assert call["args"][call["args"].index("--output-name") + 1] == "voice_m4a_stt"
    assert call["stdin"] is subprocess.DEVNULL
    assert call["env"]["PATH"].startswith("/opt/homebrew/bin")


def test_missing_engine_returns_failure_reason(tmp_path: Path) -> None:
    words, why = Transcriber(binary=tmp_path / "없음", runner=_Runner())(str(tmp_path / "a.m4a"))
    assert words is None and "받아쓰기 엔진이 없다" in why


def test_a_nonzero_exit_code_is_a_failure(tmp_path: Path) -> None:
    runner = _Runner(code=1, stderr="line1\nffmpeg not found")
    words, why = Transcriber(binary=_engine(tmp_path), runner=runner)(str(tmp_path / "a.m4a"))
    assert words is None and "종료 코드 1" in why and "ffmpeg not found" in why


def test_timeout_counts_as_failure(tmp_path: Path) -> None:
    runner = _Runner(error=subprocess.TimeoutExpired("x", 1))
    words, why = Transcriber(binary=_engine(tmp_path), runner=runner, timeout_sec=1)(
        str(tmp_path / "a.m4a"))
    assert words is None and "1초 안에 끝나지 않았다" in why


def test_empty_post_is_failure(tmp_path: Path) -> None:
    runner = _Runner(text="  \n ")
    words, why = Transcriber(binary=_engine(tmp_path), runner=runner)(str(tmp_path / "a.m4a"))
    assert words is None and "말소리를 찾지 못했다" in why


def test_two_clips_differing_only_in_extension_do_not_overlap_text_files(tmp_path: Path) -> None:
    runner = _Runner()
    t = Transcriber(binary=_engine(tmp_path), runner=runner)
    for n in ("voice.m4a", "voice.webm"):
        (tmp_path / n).write_bytes(b"x")
        t(str(tmp_path / n))
    names = [c["args"][c["args"].index("--output-name") + 1] for c in runner.calls]
    assert len(set(names)) == 2


def test_the_transcript_file_of_a_past_execution_is_not_read_as_this_result(tmp_path: Path) -> None:
    clip = tmp_path / "voice.m4a"
    clip.write_bytes(b"x")
    (tmp_path / "voice_m4a_stt.txt").write_text("지난번 말")
    runner = _Runner(text=None)
    words, why = Transcriber(binary=_engine(tmp_path), runner=runner)(str(clip))
    assert words is None and "종료 코드 0" in why


def _saved() -> tuple[dict[str, Any], ...]:
    return (
        {"name": "voice.m4a", "mimetype": "audio/mp4", "local_path": "/a/voice.m4a"},
        {"name": "photo.png", "mimetype": "image/png", "local_path": "/a/photo.png"},
    )


def test_attachment_saving_does_not_transcribe(tmp_path: Path) -> None:
    store = AttachmentStore(
        attach_dir=tmp_path / "attach",
        token_provider=lambda: "xoxb",
        downloader=lambda url, token: DownloadResult("application/octet-stream", b"data"),
    )
    files, missed = store.download({"ts": "1.0", "files": [
        {"name": "voice.m4a", "mimetype": "audio/mp4", "url_private": "https://s/1", "size": 4},
    ]})
    assert missed == 0
    assert "transcript" not in files[0] and "transcript_error" not in files[0]


def test_transcribes_only_voice_attachments() -> None:
    calls: list[str] = []

    def fake(path: str) -> tuple[str | None, str]:
        calls.append(path)
        return "회의 잡아 줘", ""

    voice, photo = transcribe_files(_saved(), fake)
    assert calls == ["/a/voice.m4a"]
    assert voice["transcript"] == "회의 잡아 줘"
    assert "transcript" not in photo and "transcript_error" not in photo


def test_a_dictation_failure_carries_the_reason() -> None:
    files = transcribe_files(_saved(), lambda p: (None, "받아쓰기 실패, 종료 코드 1 : x"))
    assert files[0]["transcript_error"] == "받아쓰기 실패, 종료 코드 1 : x"
    assert "transcript" not in files[0]


def test_a_dictation_exception_is_also_carried_as_a_failure() -> None:
    def boom(path: str) -> tuple[str | None, str]:
        raise RuntimeError("터짐")

    files = transcribe_files(_saved(), boom)
    assert "받아쓰기를 실행하지 못했다" in files[0]["transcript_error"]


def test_without_a_dictation_engine_it_is_carried_as_a_failure() -> None:
    files = transcribe_files(_saved(), None)
    assert "받아쓰기 엔진이 설정되지 않았다" in files[0]["transcript_error"]


def test_does_not_retranscribe_already_transcribed_attachment() -> None:
    calls: list[str] = []
    done = ({"name": "v.m4a", "mimetype": "audio/mp4", "local_path": "/a/v.m4a",
             "transcript": "앞서 들은 말"},)

    def transcribe(path: str) -> tuple[str, str]:
        calls.append(path)
        return ("x", "")

    files = transcribe_files(done, transcribe)
    assert calls == [] and files[0]["transcript"] == "앞서 들은 말"


def test_attachment_only_speech_is_a_request() -> None:
    base = RequestContext(channel="C1", user="U1", ts="1.0", thread_ts="1.0", text="  ")
    assert base.has_no_request
    with_file = RequestContext(channel="C1", user="U1", ts="1.0", thread_ts="1.0", text="",
                               files=({"name": "voice.m4a"},))
    assert not with_file.has_no_request


def test_puts_the_dictated_words_and_instruction_in_the_prompt() -> None:
    ctx = CompositionContext(principal=STRANGER, files=(
        {"name": "voice.m4a", "mimetype": "audio/mp4", "local_path": "/a/voice.m4a",
         "transcript": "회의 잡아 줘"},
    ))
    text = AttachmentSection().render(ctx)
    assert "  - 받아쓴 말 : 회의 잡아 줘" in text
    assert "받아쓴 말을 그 사람의 요청으로 보고 답한다." in text
    assert "음성 파일은 열지 않는다." in text
    assert "> 들은 말 : <받아쓴 말>" in text
    assert "그 경로를 열어" not in text


def test_puts_the_dictation_failure_in_the_prompt() -> None:
    ctx = CompositionContext(principal=STRANGER, files=(
        {"name": "voice.m4a", "mimetype": "audio/mp4", "local_path": "/a/voice.m4a",
         "transcript_error": "받아쓴 글이 비어 있다"},
        {"name": "photo.png", "mimetype": "image/png", "local_path": "/a/photo.png"},
    ))
    text = AttachmentSection().render(ctx)
    assert "  - 받아쓰기 실패 : 받아쓴 글이 비어 있다" in text
    assert "내용을 짐작하지 않는다" in text
    assert "그 경로를 열어 내용을 직접 보고 답한다." in text
