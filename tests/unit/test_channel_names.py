"""Channel name comes from channel config if set, otherwise from one cached Slack lookup."""

from __future__ import annotations

from typing import Any

from slack_cli_agent.slack.channel_names import ChannelNameResolver


class _FakeSlackClient:
    def __init__(self, names: dict[str, str] | None = None) -> None:
        self._names = names or {}
        self.call_count = 0

    def conversations_info(self, *, channel: str) -> dict[str, Any]:
        self.call_count += 1
        if channel not in self._names:
            raise RuntimeError("채널 조회 실패")
        return {"channel": {"name": self._names[channel]}}


def _configured(table: dict[str, str]):
    def lookup(channel: str) -> str:
        return table.get(channel, "")

    return lookup


def test_name_in_config_means_no_slack_lookup() -> None:
    client = _FakeSlackClient({"C1": "슬랙쪽"})
    resolver = ChannelNameResolver(client, _configured({"C1": "설정쪽"}))

    assert resolver.resolve("C1") == "설정쪽"
    assert client.call_count == 0


def test_name_comes_from_slack_when_absent_from_config() -> None:
    client = _FakeSlackClient({"C1": "일반"})
    resolver = ChannelNameResolver(client, _configured({}))

    assert resolver.resolve("C1") == "일반"


def test_the_second_lookup_comes_from_the_cache() -> None:
    client = _FakeSlackClient({"C1": "일반"})
    resolver = ChannelNameResolver(client, _configured({}))

    assert resolver.resolve("C1") == "일반"
    assert resolver.resolve("C1") == "일반"
    assert client.call_count == 1


def test_a_failed_lookup_returns_the_channel_id_and_does_not_look_up_again() -> None:
    client = _FakeSlackClient({})
    resolver = ChannelNameResolver(client, _configured({}))

    assert resolver.resolve("C1") == "C1"
    assert resolver.resolve("C1") == "C1"
    assert client.call_count == 1


def test_response_without_name_is_seen_as_channel_id() -> None:
    class _NoName:
        call_count = 0

        def conversations_info(self, *, channel: str) -> dict[str, Any]:
            return {"channel": {}}

    resolver = ChannelNameResolver(_NoName(), _configured({}))

    assert resolver.resolve("C1") == "C1"


def test_does_not_look_up_empty_channel_id() -> None:
    client = _FakeSlackClient({"C1": "일반"})
    resolver = ChannelNameResolver(client, _configured({}))

    assert resolver.resolve("") == ""
    assert client.call_count == 0


def test_is_callable() -> None:
    client = _FakeSlackClient({"C1": "일반"})
    resolver = ChannelNameResolver(client, _configured({}))

    assert resolver("C1") == "일반"


class TestCacheExpiry:
    """Caching a failure forever lets one brief rate limit freeze a channel to its ID."""

    def _resolver(self, client: _FakeSlackClient, clock_time: list[float]) -> ChannelNameResolver:
        return ChannelNameResolver(
            client,
            _configured({}),
            now=lambda: clock_time[0],
            ttl_sec=3600.0,
            failure_ttl_sec=60.0,
        )

    def test_failure_is_looked_up_again_after_short_expiry(self) -> None:
        clock_time = [0.0]
        client = _FakeSlackClient({})
        resolver = self._resolver(client, clock_time)

        assert resolver.resolve("C1") == "C1"
        clock_time[0] = 61.0
        client._names["C1"] = "일반"

        assert resolver.resolve("C1") == "일반"
        assert client.call_count == 2

    def test_returns_channel_id_even_while_failure_cached(self) -> None:
        # A failure caches as an empty string, but callers still get the channel ID.
        clock_time = [0.0]
        client = _FakeSlackClient({})
        resolver = self._resolver(client, clock_time)

        assert resolver.resolve("C1") == "C1"
        clock_time[0] = 30.0
        assert resolver.resolve("C1") == "C1"
        assert client.call_count == 1

    def test_failure_is_not_looked_up_again_before_expiry(self) -> None:
        clock_time = [0.0]
        client = _FakeSlackClient({})
        resolver = self._resolver(client, clock_time)

        resolver.resolve("C1")
        clock_time[0] = 59.0
        resolver.resolve("C1")

        assert client.call_count == 1

    def test_success_is_looked_up_again_after_long_expiry(self) -> None:
        clock_time = [0.0]
        client = _FakeSlackClient({"C1": "옛이름"})
        resolver = self._resolver(client, clock_time)

        assert resolver.resolve("C1") == "옛이름"
        clock_time[0] = 3601.0
        client._names["C1"] = "새이름"

        assert resolver.resolve("C1") == "새이름"

    def test_success_is_not_looked_up_again_before_expiry(self) -> None:
        clock_time = [0.0]
        client = _FakeSlackClient({"C1": "일반"})
        resolver = self._resolver(client, clock_time)

        resolver.resolve("C1")
        clock_time[0] = 3599.0
        resolver.resolve("C1")

        assert client.call_count == 1
