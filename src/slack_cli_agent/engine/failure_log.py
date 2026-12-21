"""Log line for a run that exited nonzero."""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)


def log_nonzero_exit(
    engine_name: str, returncode: int, outcome: str, streams: tuple[str, str], width: int,
) -> None:
    """Logs the head of both streams and, when stdout is longer, its tail.

    A stream-json run opens with a long init event and ends with the result
    event, so the head alone never shows why it failed. `streams` is
    (stdout, stderr), already redacted; `outcome` is the finished phrase naming the failure reason and exit cause.
    """
    stdout, stderr = streams
    log.warning(
        "엔진 %s 가 종료코드 %d 로 끝났습니다 %s 출력(앞 %d자) stdout=%r stderr=%r",
        engine_name, returncode, outcome, width, stdout[:width], stderr[:width],
    )
    if len(stdout) > width:
        log.warning("엔진 %s 실패 출력 끝부분(끝 %d자) stdout_tail=%r", engine_name, width, stdout[-width:])
