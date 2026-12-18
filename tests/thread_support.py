"""Thread draining shared by the conftest fixture and its tests."""

from __future__ import annotations

import threading
import time

THREAD_DRAIN_SEC = 5.0


def _is_pool_worker(thread: threading.Thread) -> bool:
    """An idle ThreadPoolExecutor worker stays alive for the process and runs no test code."""
    target = getattr(thread, "_target", None)
    return getattr(target, "__module__", None) == "concurrent.futures.thread"


def join_threads_started_by_test(before: set[threading.Thread]) -> bool:
    """Waits for threads the test left running, up to a shared bound.

    Returns False when one is still alive at the bound.

    A worker's job thread outlives run_forever when the requesting turn's grace expires,
    and its heartbeat thread keeps querying. Closing that thread's connection from the
    main thread mid-query crashes the interpreter (a segfault that takes the xdist worker
    down), so the connections are closed only after those threads have finished.
    """
    deadline = time.monotonic() + THREAD_DRAIN_SEC
    leftover = [
        t
        for t in set(threading.enumerate()) - before
        if t is not threading.current_thread() and not _is_pool_worker(t)
    ]
    for thread in leftover:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    return not any(thread.is_alive() for thread in leftover)
