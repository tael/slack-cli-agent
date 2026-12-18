"""A reply that registers a watch says when the first check runs at the latest."""

from __future__ import annotations

from datetime import datetime
from typing import cast

from slack_cli_agent.core.pipeline import RequestPipeline
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.reliability.watchjobs import WatchJobPort
from slack_cli_agent.reliability.watchresult import WatchResultReader

NOW = datetime(2026, 11, 29, 16, 51, tzinfo=KST).timestamp()


class _Results:
    def __init__(self, launched: bool) -> None:
        self._launched = launched

    def launched(self, run_id: str) -> bool:
        return self._launched


def _pipeline(*, eta: float | None = 600, launched: bool = False, queue: object | None = object()):
    p = RequestPipeline.__new__(RequestPipeline)
    p._watch_eta_sec = eta
    p._watch_queue = cast(WatchJobPort | None, queue)
    p._watch_results = cast(WatchResultReader, _Results(launched))
    p._now = lambda: NOW
    return p


def test_watch_reply_gets_eta_line() -> None:
    out = _pipeline()._with_watch_eta("본문", False, "재기동 확인", "r1", "", None)
    assert out == "본문\n\n> 다음 확인 : 17:01 까지"


def test_launched_background_work_counts_as_watch() -> None:
    out = _pipeline(launched=True)._with_watch_eta("본문", False, "", "r1", "", None)
    assert out.endswith("> 다음 확인 : 17:01 까지")


def test_no_line_without_watch_or_on_closing_or_unwired() -> None:
    assert _pipeline()._with_watch_eta("본문", False, "", "r1", "", None) == "본문"
    assert _pipeline()._with_watch_eta("본문", True, "재기동 확인", "r1", "", None) == "본문"
    assert _pipeline(eta=None)._with_watch_eta("본문", False, "x", "r1", "", None) == "본문"
    assert _pipeline(queue=None)._with_watch_eta("본문", False, "x", "r1", "", None) == "본문"


def test_dated_watch_shows_date() -> None:
    out = _pipeline()._with_watch_eta("본문", False, "x", "r1", "", "2026-12-01")
    assert out.endswith("> 다음 확인 : 12-01 09:10 까지")
