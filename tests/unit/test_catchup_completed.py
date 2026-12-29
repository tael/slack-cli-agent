"""Catch-up reply pairing when a thread also holds finished requests."""

from __future__ import annotations

from typing import Any

import pytest
from test_reliability import FakeHistoryReader, make_service


def _asked(ts: str, mark: str = "", by: str = "U_BOT") -> dict[str, Any]:
    message: dict[str, Any] = {"ts": ts, "user": "U1", "text": f"<@U_BOT> 질문 {ts}"}
    if mark:
        message["reactions"] = [{"name": mark, "users": [by]}]
    return message


def _reply(ts: str) -> dict[str, Any]:
    return {"ts": ts, "bot_id": "B123", "text": "답변"}


class TestFindMissedBesideCompletedRequests:
    @staticmethod
    def _missed(*thread: dict[str, Any]) -> list[str]:
        root = thread[0]["ts"]
        history = FakeHistoryReader(
            history={"C1": [{**thread[0], "reply_count": len(thread) - 1, "latest_reply": thread[-1]["ts"]}]},
            threads={root: list(thread)},
        )
        return [m.ts for m in make_service(history).find_missed("C1", window=3600).value()]

    def test_the_reply_to_a_completed_request_does_not_bury_an_earlier_one(self) -> None:
        missed = self._missed(_asked("99000.0"), _asked("99100.0", "white_check_mark"), _reply("99200.0"))

        assert missed == ["99000.0"]

    def test_requests_completed_together_share_one_reply(self) -> None:
        missed = self._missed(
            _asked("99000.0"),
            _asked("99100.0", "white_check_mark"),
            _asked("99110.0", "white_check_mark"),
            _reply("99200.0"),
        )

        assert missed == ["99000.0"]

    def test_a_completed_request_older_than_the_window_keeps_its_reply(self) -> None:
        missed = self._missed(_asked("96000.0", "white_check_mark"), _asked("96500.0"), _reply("96600.0"))

        assert missed == ["96500.0"]

    def test_the_reply_to_a_watched_request_does_not_bury_an_earlier_one(self) -> None:
        missed = self._missed(_asked("99000.0"), _asked("99100.0", "mag"), _reply("99200.0"))

        assert missed == ["99000.0"]

    def test_a_watched_and_a_completed_request_are_both_answered(self) -> None:
        missed = self._missed(
            _asked("99000.0", "mag"), _asked("99100.0", "white_check_mark"), _reply("99200.0"), _reply("99210.0")
        )

        assert missed == []

    @pytest.mark.parametrize("mark", ["white_check_mark", "bow"])
    def test_a_request_closed_without_a_reply_does_not_take_the_next_one(self, mark: str) -> None:
        by = "U2" if mark == "white_check_mark" else "U_BOT"

        missed = self._missed(_asked("99000.0", mark, by), _asked("99100.0"), _reply("99200.0"), _asked("99300.0"))

        assert missed == ["99300.0"]
