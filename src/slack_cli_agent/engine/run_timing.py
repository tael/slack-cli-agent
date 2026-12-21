"""Wall-clock stamps of one engine run: start, prompt delivery, first output, first model message."""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Callable, Mapping
from typing import Any

from ..core.audit_engine_timing import ENGINE_TIMING_RAW_KEY


class RunTiming:
    def __init__(
        self, wall: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic,
    ) -> None:
        self._wall = wall
        self._mono = mono
        self.engine_start_at = wall()
        self.prompt_sent_at: float | None = None
        self.first_output_at: float | None = None
        self.first_assistant_at: float | None = None
        self.silence_flagged_at: float | None = None
        self._sent_mono: float | None = None

    def mark_sent(self) -> None:
        """The prompt reached the engine; only output after this counts as a reply to it."""
        if self.prompt_sent_at is None:
            self.prompt_sent_at = self._wall()
            self._sent_mono = self._mono()

    def on_event(self, event: Mapping[str, Any] | None) -> None:
        """One stdout line of the engine, parsed when it is a JSON object."""
        if self.prompt_sent_at is None:
            return
        if self.first_output_at is None:
            self.first_output_at = self._wall()
        if self.first_assistant_at is None and event is not None and event.get("type") == "assistant":
            self.first_assistant_at = self._wall()

    def silent_for(self, limit: float) -> bool:
        """Whether the prompt was delivered more than `limit` seconds ago and nothing has come back."""
        if self._sent_mono is None or self.first_output_at is not None:
            return False
        return self._mono() - self._sent_mono > limit

    def flag_silence(self) -> None:
        if self.silence_flagged_at is None:
            self.silence_flagged_at = self._wall()

    def as_dict(self) -> dict[str, float]:
        stamps = {
            "engine_start_at": self.engine_start_at, "prompt_sent_at": self.prompt_sent_at,
            "first_output_at": self.first_output_at, "first_assistant_at": self.first_assistant_at,
            "silence_flagged_at": self.silence_flagged_at,
        }
        return {name: round(value, 3) for name, value in stamps.items() if value is not None}


def with_engine_timing(response: Any, completed: Any) -> Any:
    """The response with the run's stamps in its raw, when the run recorded any."""
    timing = getattr(completed, "timing", None)
    if not timing:
        return response
    return dataclasses.replace(response, raw={**response.raw, ENGINE_TIMING_RAW_KEY: dict(timing)})
