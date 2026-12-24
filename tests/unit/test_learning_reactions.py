
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from slack_cli_agent.learning.reactions import ReactionCollector


class FakeThreads:

    def __init__(
        self,
        by_key: Mapping[tuple[str, str], list[Mapping[str, Any]]],
        raise_on: frozenset[tuple[str, str]] = frozenset(),
    ) -> None:
        self._by_key = by_key
        self._raise_on = raise_on
        self.calls: list[tuple[str, str, int]] = []

    def read_history(
        self, channel: str, oldest: float, limit: int
    ) -> list[Mapping[str, Any]] | None:
        raise NotImplementedError("이 시험에서는 안 쓴다")

    def read_thread(
        self, channel: str, thread_ts: str, limit: int, oldest: float | None = None
    ) -> list[Mapping[str, Any]]:
        self.calls.append((channel, thread_ts, limit))
        if (channel, thread_ts) in self._raise_on:
            raise RuntimeError("조회 실패")
        return list(self._by_key.get((channel, thread_ts), []))

    def read_full_thread(
        self, channel: str, thread_ts: str, page_size: int
    ) -> list[Mapping[str, Any]] | None:
        raise NotImplementedError("이 시험에서는 안 쓴다")


def make_collector(
    day_map: Mapping[str, str],
    thread_map: Mapping[tuple[str, str], list[Mapping[str, Any]]],
    *,
    raise_on: frozenset[tuple[str, str]] = frozenset(),
    channel_ids: Mapping[str, str] | None = None,
    limit: int = 50,
    ts_by_text: Mapping[str, Sequence[str]] | None = None,
) -> tuple[Callable[[], Mapping[str, Sequence[Mapping[str, object]]]], FakeThreads]:
    channel_ids = channel_ids or {}
    ts_by_text = ts_by_text or {}
    threads = FakeThreads(thread_map, raise_on=raise_on)
    collector = ReactionCollector(
        threads=threads,
        thread_timestamps=lambda text: tuple(ts_by_text.get(text, ())),
        channel_id_of=lambda name: channel_ids.get(name),
        limit=limit,
    )
    return lambda: collector.collect(day_map), threads


class TestReactionCollector:
    def test_includes_human_message_after_bot_response_as_reaction(self) -> None:
        collect, _ = make_collector(
            day_map={"공지": "- 스레드 : 111.222"},
            thread_map={
                ("C1", "111.222"): [
                    {"bot_id": "B1", "text": "봇 응답"},
                    {"text": "고마워요"},
                ]
            },
            channel_ids={"공지": "C1"},
            ts_by_text={"- 스레드 : 111.222": ("111.222",)},
        )
        result = collect()
        assert result == {
            "공지": ({"channel": "공지", "thread": "111.222", "text": "고마워요"},)
        }

    def test_excluded_if_no_bot_message_precedes_bot_message(self) -> None:
        collect, _ = make_collector(
            day_map={"공지": "본문"},
            thread_map={
                ("C1", "111.222"): [
                    {"text": "봇이 답하기 전에 남긴 말"},
                    {"bot_id": "B1", "text": "봇 응답"},
                ]
            },
            channel_ids={"공지": "C1"},
            ts_by_text={"본문": ("111.222",)},
        )
        result = collect()
        assert result == {}

    def test_message_with_bot_id_is_not_reaction(self) -> None:
        collect, _ = make_collector(
            day_map={"공지": "본문"},
            thread_map={
                ("C1", "111.222"): [
                    {"bot_id": "B1", "text": "첫 응답"},
                    {"bot_id": "B2", "text": "다른 봇도 말했다"},
                ]
            },
            channel_ids={"공지": "C1"},
            ts_by_text={"본문": ("111.222",)},
        )
        result = collect()
        assert result == {}

    def test_whitespace_only_body_is_excluded(self) -> None:
        collect, _ = make_collector(
            day_map={"공지": "본문"},
            thread_map={
                ("C1", "111.222"): [
                    {"bot_id": "B1", "text": "봇 응답"},
                    {"text": "   "},
                ]
            },
            channel_ids={"공지": "C1"},
            ts_by_text={"본문": ("111.222",)},
        )
        result = collect()
        assert result == {}

    def test_cuts_body_to_a_thousand_chars(self) -> None:
        long_text = "가" * 1500
        collect, _ = make_collector(
            day_map={"공지": "본문"},
            thread_map={
                ("C1", "111.222"): [
                    {"bot_id": "B1", "text": "봇 응답"},
                    {"text": long_text},
                ]
            },
            channel_ids={"공지": "C1"},
            ts_by_text={"본문": ("111.222",)},
        )
        result = collect()
        assert len(str(result["공지"][0]["text"])) == 1000

    def test_unknown_channel_id_is_skipped(self) -> None:
        collect, threads = make_collector(
            day_map={"모르는채널": "본문"},
            thread_map={},
            channel_ids={},
            ts_by_text={"본문": ("111.222",)},
        )
        result = collect()
        assert result == {}
        assert threads.calls == []

    def test_thread_lookup_failure_skips_only_that_thread_and_continues(self) -> None:
        collect, _ = make_collector(
            day_map={"공지": "본문"},
            thread_map={
                ("C1", "222.222"): [
                    {"bot_id": "B1", "text": "봇 응답"},
                    {"text": "이건 잡힌다"},
                ]
            },
            raise_on=frozenset({("C1", "111.222")}),
            channel_ids={"공지": "C1"},
            ts_by_text={"본문": ("111.222", "222.222")},
        )
        result = collect()
        assert result == {
            "공지": ({"channel": "공지", "thread": "222.222", "text": "이건 잡힌다"},)
        }

    def test_a_channel_without_reactions_does_not_put_the_key(self) -> None:
        collect, _ = make_collector(
            day_map={"공지": "본문", "잡담": "본문2"},
            thread_map={
                ("C1", "111.222"): [{"bot_id": "B1", "text": "봇 응답"}],
                ("C2", "333.333"): [
                    {"bot_id": "B1", "text": "봇 응답"},
                    {"text": "반응"},
                ],
            },
            channel_ids={"공지": "C1", "잡담": "C2"},
            ts_by_text={"본문": ("111.222",), "본문2": ("333.333",)},
        )
        result = collect()
        assert set(result.keys()) == {"잡담"}

    def test_limit_is_passed_to_the_thread_lookup(self) -> None:
        collect, threads = make_collector(
            day_map={"공지": "본문"},
            thread_map={("C1", "111.222"): []},
            channel_ids={"공지": "C1"},
            ts_by_text={"본문": ("111.222",)},
            limit=7,
        )
        collect()
        assert threads.calls == [("C1", "111.222", 7)]
