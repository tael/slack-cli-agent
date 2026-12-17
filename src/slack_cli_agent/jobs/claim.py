"""The claim the current thread is handling a job under, so work done while handling can be fenced."""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager

from .ports import Job, JobFence

_current: contextvars.ContextVar[JobFence | None] = contextvars.ContextVar("job_claim", default=None)


@contextmanager
def holding_claim(job: Job) -> Iterator[None]:
    token = _current.set(JobFence(job.id, job.lease))
    try:
        yield
    finally:
        _current.reset(token)


def current_fence() -> JobFence | None:
    return _current.get()
