"""Background watch result judgment: success vs failure from a marker.

Reads directly the exit-status marker a background command leaves at the end of
its result file.
"""

from __future__ import annotations

import logging
import re
import time
from enum import Enum, auto
from pathlib import Path, PurePosixPath

_LOGGER = logging.getLogger(__name__)

MARKER_PREFIX = "__SCA_WATCH_EXIT__="
"""Also written into the prompt guidance."""

# Anchored at both ends: the command's own output can carry this string, and
# the real marker is printed alone on its line.
_HEREDOC_TAG = "SCA_CMD_EOF"

_MARKER_RE = re.compile(r"^\s*" + re.escape(MARKER_PREFIX) + r"(-?\d+)\s*$")


class WatchOutcome(Enum):
    #: The result file has no marker yet; the launched job is still running.
    RUNNING = auto()
    #: No result file at all; this condition watch never launched a background job.
    NOT_LAUNCHED = auto()
    SUCCEEDED = auto()
    FAILED = auto()
    UNKNOWN = auto()


def _is_safe_run_id(run_id: str) -> bool:
    if run_id in ("", ".", ".."):
        return False
    # Filter separators and parent-path pieces with PurePosixPath; run_id must be a
    # single filename component.
    parts = PurePosixPath(run_id).parts
    return len(parts) == 1 and parts[0] == run_id


class WatchResultReader:
    """Reads background results out of one directory.

    It is a required absolute path: a default here and a default in the prompt
    note would be two places to keep in step, and a mismatch makes the watch
    silently never register.
    """

    def __init__(self, result_dir: Path) -> None:
        self._result_dir = Path(result_dir)

    @property
    def result_dir(self) -> Path:
        return self._result_dir

    def ensure_dir(self) -> None:
        """The model's own `mkdir -p` was the only thing creating this."""
        try:
            self._result_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            _LOGGER.warning("감시 결과 디렉터리를 못 만들었다: %s (%s)", self._result_dir, exc)

    def path_for(self, run_id: str) -> Path | None:
        if not _is_safe_run_id(run_id):
            return None
        return self._result_dir / f"{run_id}.out"

    def launched(self, run_id: str) -> bool:
        """Whether the background work for this run_id was actually started.

        The result file is the evidence: the shell redirection creates it the
        moment nohup runs, so its presence means the work started. The script
        file comes one step earlier — having only that means nohup failed or
        the engine stopped halfway, and registering then leaves a watch nobody
        can ever finish.
        """
        path = self.path_for(run_id)
        if path is None:
            return False
        return path.is_file()

    def read(self, run_id: str) -> WatchOutcome:
        path = self.path_for(run_id)
        if path is None:
            return WatchOutcome.UNKNOWN

        # The redirection creates this file the moment nohup runs, so its
        # absence means no background work was ever started -- a watch the
        # engine registered by tag alone. Reporting RUNNING for that made the
        # checker skip the engine call forever.
        if not path.exists():
            return WatchOutcome.NOT_LAUNCHED

        try:
            body = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            _LOGGER.warning("감시 결과 파일을 못 읽었다: %s (%s)", path, exc)
            return WatchOutcome.UNKNOWN

        # Last one wins: the command may run more than once into the same file.
        status: int | None = None
        for line in body.splitlines():
            found = _MARKER_RE.match(line)
            if found:
                status = int(found.group(1))

        if status is None:
            return WatchOutcome.RUNNING
        return WatchOutcome.SUCCEEDED if status == 0 else WatchOutcome.FAILED


    def cleanup(self, *, older_than_sec: float, now: float | None = None) -> int:
        """Deletes result and script files older than older_than_sec, returning
        how many went.

        A run_id is issued per request, so work that started without a watch tag
        or whose registration failed leaves both files behind with nobody
        reading them. The cut must stay above watch_job_max_age_sec:
        a job still in the queue needs its result file.
        """
        cut = (now if now is not None else time.time()) - older_than_sec
        removed = 0
        strangers = 0
        try:
            for path in self._result_dir.glob("*"):
                if not path.is_file():
                    continue
                if path.name.startswith("."):
                    # The OS puts .DS_Store here. A warning nobody can act on
                    # makes the real one unreadable.
                    continue
                if path.suffix not in (".out", ".sh"):
                    # Nothing else should be written here. Counting it is how
                    # a model using this directory for something else shows up.
                    strangers += 1
                    continue
                if path.stat().st_mtime >= cut:
                    continue
                path.unlink()
                removed += 1
        except OSError as exc:
            _LOGGER.warning("감시 결과 파일을 정리하지 못했다 : %s (%s)", self._result_dir, exc)
        if strangers:
            _LOGGER.warning(
                "감시 결과 디렉터리에 결과 파일이 아닌 것이 %d 건 있다 : %s",
                strangers, self._result_dir,
            )
        return removed


#: Double quotes are what keeps a path with a space in one piece; these
#: characters would still be read by the shell inside them.
_UNQUOTABLE = ('"', "$", "`", "\\")


def background_command(command: str, run_id: str, out_dir: str) -> str:
    """Raises on a name the reader would refuse: building a command that writes
    where nothing will look for it is worse than failing here.

    The command goes into a script file rather than into `sh -c`: a quote in
    the command would otherwise break the wrapper's quoting, and the marker
    would never be written.
    """
    if not _is_safe_run_id(run_id):
        raise ValueError(f"결과 파일 이름으로 쓸 수 없다 : {run_id!r}")
    if any(line.strip() == _HEREDOC_TAG for line in command.splitlines()):
        raise ValueError(f"명령에 heredoc 종료 표시가 들어 있다 : {_HEREDOC_TAG}")
    if any(bad in out_dir for bad in _UNQUOTABLE):
        raise ValueError(f"결과 디렉터리에 셸이 해석하는 글자가 있다 : {out_dir!r}")
    script = f"{out_dir}/{run_id}.sh"
    # Same shape as the prompt note, down to pipefail: the model copies that
    # line and this builds it, so a fix applied to one only would split them.
    wrapper = (
        f'bash -o pipefail "{script}"; status=$?; '
        f'printf "\\n{MARKER_PREFIX}%s\\n" "$status"; exit "$status"'
    )
    return (
        f'mkdir -p "{out_dir}"\n'
        f"cat > \"{script}\" <<'{_HEREDOC_TAG}'\n{command}\n{_HEREDOC_TAG}\n"
        f"nohup sh -c '{wrapper}' > \"{out_dir}/{run_id}.out\" 2>&1 &\n"
    )


_LAUNCH_HEAD_RE = re.compile(
    r'mkdir -p "(?P<dir>[^"\n]+)"\n'
    r'cat > "(?P=dir)/(?P<run_id>[^"/\n]+)\.sh" <<\'' + _HEREDOC_TAG + r"'\n"
    r"(?P<body>.*?)\n" + _HEREDOC_TAG + r"\n",
    re.DOTALL,
)


def is_background_launch(command: str) -> bool:
    """``command`` is the block ``background_command`` builds and nothing else,
    so it returns at once whatever the script inside does.

    A short look at the block's own result file may follow it.
    """
    command = command.strip()
    head = _LAUNCH_HEAD_RE.match(command)
    if head is None:
        return False
    try:
        block = background_command(head["body"], head["run_id"], head["dir"]).rstrip()
    except ValueError:
        return False
    if not command.startswith(block):
        return False
    result = re.escape(f"{head['dir']}/{head['run_id']}.out")
    look = rf'\s*(?:(?:sleep [1-5]\s*[;\n]\s*)?cat (?:"{result}"|{result}))?'
    return re.fullmatch(look, command[len(block):]) is not None
