"""Transcribes voice attachments locally with mlx-whisper.

launchd's PATH has no ffmpeg, so mlx-whisper cannot open files; the executable path and PATH are passed explicitly.
On failure the text is None and the reason is returned as is.
"""
from __future__ import annotations

import logging
import os
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

#: (text, failure reason). The reason is empty on success; the text is None on failure.
TranscribeResult = tuple[str | None, str]
TranscribeFn = Callable[[str], TranscribeResult]

DEFAULT_MODEL = "mlx-community/whisper-large-v3-turbo"
DEFAULT_TIMEOUT_SEC = 180
STT_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def is_audio(mimetype: str | None) -> bool:
    return (mimetype or "").startswith("audio/")


class Transcriber:
    def __init__(
        self,
        binary: Path | None = None,
        model: str = DEFAULT_MODEL,
        language: str = "ko",
        timeout_sec: int = DEFAULT_TIMEOUT_SEC,
        runner: Callable[..., Any] = subprocess.run,
    ) -> None:
        # Home is read at call time; fixing it at import would ignore the HOME that test isolation sets.
        self._binary = binary
        self._model = model
        self._language = language
        self._timeout_sec = timeout_sec
        self._runner = runner

    @property
    def binary(self) -> Path:
        return self._binary or Path.home() / ".local/bin/mlx_whisper"

    def __call__(self, path: str) -> TranscribeResult:
        exe = self.binary
        if not exe.exists():
            return None, f"받아쓰기 엔진이 없다 : {exe}"
        # Same directory as the attachment: a subdirectory would escape attachment cleanup.
        out = Path(path).parent
        # A dot makes mlx-whisper treat the tail as an extension and cut it, so the extension goes into the name;
        # the stem alone would let voice.m4a and voice.webm of one message share a text file.
        name = Path(path).name.replace(".", "_") + "_stt"
        txt = out / f"{name}.txt"
        # A retry may download into the same ts directory and leave the previous text file; if the engine exits 0
        # without rewriting it, that text would be read as this result, so delete it first.
        try:
            txt.unlink(missing_ok=True)
        except OSError as exc:
            return None, f"지난 받아쓰기 결과를 지우지 못했다 : {exc}"
        env = dict(os.environ, PATH=STT_PATH + ":" + os.environ.get("PATH", ""))
        try:
            proc = self._runner(
                [str(exe), str(path), "--model", self._model, "--language", self._language,
                 "-f", "txt", "-o", str(out), "--output-name", name, "--verbose", "False"],
                capture_output=True, text=True, timeout=self._timeout_sec, env=env,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return None, f"받아쓰기가 {self._timeout_sec}초 안에 끝나지 않았다"
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            return None, f"받아쓰기를 실행하지 못했다 : {exc}"
        if proc.returncode != 0 or not txt.exists():
            tail = (proc.stderr or "").strip().splitlines()[-1:] or [""]
            return None, f"받아쓰기 실패, 종료 코드 {proc.returncode} : {tail[0]}"
        heard = " ".join(txt.read_text().split())
        if not heard:
            return None, "받아쓴 글이 비어 있다. 말소리를 찾지 못했다"
        return heard, ""


def transcribe_files(
    files: Sequence[Mapping[str, Any]], transcriber: TranscribeFn | None
) -> tuple[Mapping[str, Any], ...]:
    """Attach `transcript` or `transcript_error` to each stored audio attachment.

    Called by the worker after dequeue: calling it at intake (socket handler thread) would delay the ack
    and stall later events while transcribing. A failure also carries its reason so the prompt can say so.
    """
    out: list[Mapping[str, Any]] = []
    for f in files:
        path = f.get("local_path")
        if not path or not is_audio(f.get("mimetype")) or "transcript" in f or "transcript_error" in f:
            out.append(f)
            continue
        heard = dict(f)
        if transcriber is None:
            heard["transcript_error"] = "받아쓰기 엔진이 설정되지 않았다"
            out.append(heard)
            continue
        t0 = time.time()
        try:
            words, why = transcriber(str(path))
        except Exception as exc:  # noqa: BLE001
            words, why = None, f"받아쓰기를 실행하지 못했다 : {exc}"
        log.info("음성을 받아썼다 : %s %.1f초 %s", f.get("name"),
                 time.time() - t0, "성공" if words else why)
        if words:
            heard["transcript"] = words
        else:
            heard["transcript_error"] = why or "받아쓰기 실패"
        out.append(heard)
    return tuple(out)
