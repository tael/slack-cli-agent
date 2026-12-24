"""A public channel the bot is not in is joined once and read again."""

from __future__ import annotations

from typing import cast

import pytest
from slack_sdk.errors import SlackClientError

from slack_cli_agent.reliability.channel_join import consume_self_join
from slack_cli_agent.slack.transcript import TranscriptBuilder


class _Err(SlackClientError):
    pass


class _Client:
    def __init__(self) -> None:
        self.member = False
        self.joined: list[str] = []

    def conversations_replies(self, **kw):
        if not self.member:
            raise _Err("The request failed: not_in_channel")
        return {"messages": [{"ts": "1.0"}]}

    def conversations_join(self, channel):
        if not channel.startswith("C"):
            raise _Err("method_not_supported_for_channel_type")
        self.joined.append(channel)
        self.member = True


class _Stub:
    _settings = type("S", (), {"history_max_pages": 2})()
    _read_all_replies = TranscriptBuilder._read_all_replies

    def __init__(self, client, state_dir):
        self._client = client
        self._state_dir = state_dir


def _read(client, channel, state_dir):
    stub = _Stub(client, state_dir)
    return TranscriptBuilder._read_replies_joining(cast(TranscriptBuilder, stub), channel, "1.0", 10)


def test_public_channel_is_joined_then_read(tmp_path):
    client = _Client()
    assert _read(client, "C1", tmp_path)[0]["ts"] == "1.0"
    assert client.joined == ["C1"]
    assert consume_self_join(tmp_path / "other", "C1") is False
    assert consume_self_join(tmp_path, "C1") is True
    assert consume_self_join(tmp_path, "C1") is False


def test_private_channel_is_not_joined(tmp_path):
    client = _Client()
    with pytest.raises(_Err):
        _read(client, "G1", tmp_path)
    assert client.joined == []
