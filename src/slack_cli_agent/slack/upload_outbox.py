"""Files an isolated engine hands to the bot for upload.

With `engine_run_as` set the engine cannot read the bot's Slack credentials.
Each turn gets a directory of its own; the slack-upload script copies files in
and the bot, which holds the token, posts them with the answer.

Every turn's engine runs as the same user, so the directory name is random and
its parent is not listable. The bot reads the directory as root: a file is
opened without following links and taken only when the engine user owns it, or
a planted link would make the bot post a file the engine cannot read.
"""

from __future__ import annotations

import contextlib
import logging
import os
import pwd
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from ..core.errors import ConfigError

log = logging.getLogger(__name__)

#: Env name that carries the turn's directory to the slack-upload script.
UPLOAD_OUTBOX_ENV = "SCA_UPLOAD_OUTBOX"
#: The script copies under this suffix and renames when the copy is complete.
PARTIAL_SUFFIX = ".sca-partial"
#: A directory this old was left by a process that died mid-turn.
STALE_SEC = 24 * 3600


class UploadOutbox:
    def __init__(self, root: Path, user: str) -> None:
        self._root = root
        self._user = user
        self._lock = threading.Lock()
        self._open: dict[tuple[str, str], Path] = {}

    def open(self, key: tuple[str, str]) -> Path | None:
        """A fresh directory for the turn, or None when it cannot be made."""
        self.discard(key)
        try:
            entry = pwd.getpwnam(self._user)
            self._prepare_root()
            directory = Path(tempfile.mkdtemp(prefix="turn-", dir=self._root))
            os.chown(directory, entry.pw_uid, entry.pw_gid)
        except (OSError, KeyError, ConfigError) as exc:
            log.warning("업로드 대기 폴더를 만들지 못했다 : %s", exc)
            return None
        with self._lock:
            self._open[key] = directory
        return directory

    @contextlib.contextmanager
    def claim(self, key: tuple[str, str]) -> Iterator[list[Path]]:
        """The turn's files as bot-owned copies that last as long as the context."""
        with self._lock:
            directory = self._open.get(key)
        if directory is None:
            yield []
            return
        with tempfile.TemporaryDirectory(prefix="claim-", dir=self._root) as staging:
            yield self._copy_out(directory, Path(staging))

    def discard(self, key: tuple[str, str]) -> None:
        with self._lock:
            directory = self._open.pop(key, None)
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)

    def _prepare_root(self) -> None:
        self._root.mkdir(mode=0o711, exist_ok=True)
        info = self._root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise ConfigError("업로드 대기 폴더가 봇 소유의 디렉터리가 아니다")
        # mkdir applies the umask, and an existing directory keeps its old mode.
        self._root.chmod(0o711)
        cutoff = time.time() - STALE_SEC
        for old in self._root.iterdir():
            with contextlib.suppress(OSError):
                if old.lstat().st_mtime < cutoff:
                    shutil.rmtree(old, ignore_errors=True)

    def _copy_out(self, directory: Path, staging: Path) -> list[Path]:
        copied: list[Path] = []
        try:
            uid = pwd.getpwnam(self._user).pw_uid
            dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except (OSError, KeyError) as exc:
            log.warning("업로드 대기 폴더를 열지 못했다 : %s", exc)
            return copied
        try:
            for name in sorted(os.listdir(dir_fd)):
                if name.endswith(PARTIAL_SUFFIX):
                    continue
                target = staging / name
                if _copy_owned(dir_fd, name, uid, target):
                    copied.append(target)
                else:
                    log.warning("업로드 대기 폴더의 항목을 건너뛴다 : %s", name)
        finally:
            os.close(dir_fd)
        return copied


def _copy_owned(dir_fd: int, name: str, uid: int, target: Path) -> bool:
    """Copies a regular file `uid` owns; anything else is refused."""
    try:
        # O_NONBLOCK so a FIFO does not hang the open.
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError:
        return False
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != uid:
        os.close(fd)
        return False
    try:
        with os.fdopen(fd, "rb") as source, target.open("xb") as copy:
            shutil.copyfileobj(source, copy)
    except OSError as exc:
        log.warning("업로드할 파일을 복사하지 못했다 : %s", exc)
        return False
    return True
