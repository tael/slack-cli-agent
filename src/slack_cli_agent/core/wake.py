"""Wakes the worker's idle wait when ingress has stored a job.

Ingress and worker are separate processes, so the signal is a datagram on a
Unix socket the worker binds. The queue stays the source of truth: the worker
still polls on its idle interval, and a lost or failed notice only costs that
interval. Claiming is not repeated faster, because a claim takes the write
lock even on an empty queue.
"""

from __future__ import annotations

import contextlib
import logging
import os
import select
import socket
import time
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)


class IdleWake(Protocol):
    def wait(self, timeout: float) -> bool: ...


def _has_listener(path: str) -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as probe:
            probe.setblocking(False)
            probe.sendto(b"1", path)
    except OSError:
        return False
    return True


class WakeSender:
    def __init__(self, path: Path) -> None:
        self._path = str(path)

    def notify(self) -> None:
        """Best effort and never blocking: no listener, a full buffer or a bad path is not an error."""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.setblocking(False)
                sock.sendto(b"1", self._path)
        except OSError:
            return


class WakeListener:
    """Binds the wake socket; without one, wait() is a plain sleep."""

    def __init__(self, path: Path) -> None:
        self._path = str(path)
        self._sock: socket.socket | None = None
        try:
            if os.path.exists(self._path):
                if _has_listener(self._path):
                    log.warning("작업자 깨우기 소켓을 다른 프로세스가 쓰고 있어 주기 확인만 쓴다")
                    return
                os.unlink(self._path)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            sock.setblocking(False)
            sock.bind(self._path)
            os.chmod(self._path, 0o600)
            self._sock = sock
        except OSError as exc:
            log.warning("작업자 깨우기 소켓을 열지 못해 주기 확인만 쓴다 : %s", exc)

    def wait(self, timeout: float) -> bool:
        """True when a notice arrived within timeout; all pending notices are consumed."""
        sock = self._sock
        if sock is None:
            time.sleep(timeout)
            return False
        try:
            ready, _, _ = select.select([sock], [], [], timeout)
        except (OSError, ValueError):
            time.sleep(timeout)
            return False
        if not ready:
            return False
        while True:
            try:
                sock.recv(64)
            except BlockingIOError:
                return True
            except OSError:
                return True

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            sock.close()
            with contextlib.suppress(OSError):
                os.unlink(self._path)
