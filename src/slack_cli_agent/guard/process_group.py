"""A subprocess run that kills the whole process group when it times out.

subprocess.run kills only the direct child. A grandchild it left running keeps
the pipes open and the caller waiting past the timeout.

Stdlib only: guard/plan_start runs as a bare hook script.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
from collections.abc import Mapping, Sequence

#: Seconds to wait for the pipes to close after the group was killed.
REAP_TIMEOUT_SEC = 5.0


def run_in_group(
    cmd: Sequence[str], *, input_text: str | None, timeout: float | None,
    env: Mapping[str, str] | None = None, text: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Runs `cmd` in its own session, captures stdout and stderr, and on
    timeout kills the group, then re-raises TimeoutExpired."""
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=text, env=env, start_new_session=True,
    )
    try:
        out, err = proc.communicate(input=input_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            proc.communicate(timeout=REAP_TIMEOUT_SEC)
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
