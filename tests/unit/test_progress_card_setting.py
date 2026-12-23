"""The step card is its own channel setting; the agent status follows `progress` alone."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.wiring.slack_ports import SlackPortsWiring
from slack_cli_agent.observability.progress import (
    IDLE_TEXT,
    START_TEXT,
    WorkerLine,
    channel_progress_card_enabled,
)
from slack_cli_agent.slack.progress import SlackAgentStatusProgressSink, StatusWithCardProgressSink


class StatusClient:
    """Records the calls a progress sink makes; every call succeeds."""

    def __init__(self) -> None:
        self.posted: list[dict[str, Any]] = []
        self.updated: list[dict[str, Any]] = []
        self.status_calls: list[str] = []

    def chat_postMessage(self, **kwargs: Any) -> dict[str, str]:
        self.posted.append(kwargs)
        return {"ts": "111.222"}

    def chat_update(self, **kwargs: Any) -> dict[str, str]:
        self.updated.append(kwargs)
        return {"ts": kwargs["ts"]}

    def chat_delete(self, **kwargs: Any) -> dict[str, str]:
        return {"ts": kwargs["ts"]}

    def api_call(self, method: str, json: dict[str, Any]) -> dict[str, Any]:
        assert method == "agents.sessions.setStatus"
        self.status_calls.append(json["status"])
        return {"ok": True}


def _card_of(kwargs: dict[str, Any]) -> dict[str, Any]:
    return kwargs["blocks"][0]


def _bullets(kwargs: dict[str, Any]) -> list[str]:
    items = _card_of(kwargs)["details"]["elements"][0]["elements"]
    return [item["elements"][0]["text"] for item in items]


def _sink(client: StatusClient, tmp_path: Path) -> Any:
    return _wiring(client, {}, tmp_path).progress()._sink_factory("C1", "1.0", "U1")


class _Channels:
    def __init__(self, configs: dict[str, ChannelConfig]) -> None:
        self._configs = configs

    def get(self, channel: str) -> ChannelConfig | None:
        return self._configs.get(channel)


def _wiring(client: StatusClient, channels: dict[str, ChannelConfig], tmp_path: Path) -> SlackPortsWiring:
    paths = SimpleNamespace(progress=tmp_path / "progress", audit_log=tmp_path / "audit.jsonl")
    app: Any = SimpleNamespace(
        _client=client,
        _settings=RuntimeSettings(),
        _profile=SimpleNamespace(display_name="봇", paths=paths),
        _channels=_Channels(channels),
        _once=lambda _name, build: build(),
        audit=lambda: SimpleNamespace(record=lambda *_a, **_k: None),
    )
    return SlackPortsWiring(app)


def _run(wiring: SlackPortsWiring, channel: str) -> None:
    sink = wiring.progress()._sink_factory(channel, "1.0", "U1")
    sink.open(START_TEXT)
    sink.append(["파일 읽는 중"])
    sink.close()


def _channel(**over: Any) -> ChannelConfig:
    return ChannelConfig.from_dict("C1", over)


class TestProgressCardSetting:
    def test_the_card_is_on_by_default(self) -> None:
        assert channel_progress_card_enabled(None) is True
        assert channel_progress_card_enabled(_channel()) is True

    def test_the_card_setting_turns_it_off(self) -> None:
        assert channel_progress_card_enabled(_channel(progress_card=False)) is False

    def test_card_off_still_sets_the_native_status_and_posts_no_card(self, tmp_path: Path) -> None:
        client = StatusClient()
        _run(_wiring(client, {"C1": _channel(progress_card=False)}, tmp_path), "C1")
        assert client.status_calls == ["processing", "active"]
        assert client.posted == []
        assert client.updated == []

    def test_an_unlisted_channel_gets_the_status_and_the_card(self, tmp_path: Path) -> None:
        client = StatusClient()
        _run(_wiring(client, {}, tmp_path), "C9")
        assert client.status_calls == ["processing", "active"]
        assert _card_of(client.posted[0])["type"] == "task_card"


class TestCardHoldsStepsOnly:
    @pytest.mark.parametrize("lines", [[], [IDLE_TEXT], ["답 쓰는 중"], ["답 쓰는 중", IDLE_TEXT]])
    def test_a_turn_without_a_work_step_posts_nothing(self, tmp_path: Path, lines: list[str]) -> None:
        client = StatusClient()
        sink = _sink(client, tmp_path)
        sink.set_eta("예상 1분")
        sink.open(START_TEXT)
        sink.append(lines)
        sink.fail()
        sink.close()
        assert client.posted == []
        assert client.updated == []
        assert client.status_calls == ["processing", "active"]

    def test_the_first_work_step_posts_the_card_without_the_working_marks(self, tmp_path: Path) -> None:
        client = StatusClient()
        sink = _sink(client, tmp_path)
        sink.open(START_TEXT)
        assert client.posted == []
        sink.append(["파일 읽는 중"])
        sink.append([IDLE_TEXT])
        sink.append(["명령 실행 중"])
        sink.close()
        assert len(client.posted) == 1
        assert _card_of(client.posted[0])["title"] == "파일 읽는 중"
        assert _bullets(client.updated[-1]) == ["파일 읽는 중", "명령 실행 중"]
        assert START_TEXT not in str(client.posted + client.updated)

    def test_worker_lines_stay_grouped_on_the_first_post(self, tmp_path: Path) -> None:
        client = StatusClient()
        sink = _sink(client, tmp_path)
        sink.open(START_TEXT)
        sink.append(["따로 조사 돌리는 중", WorkerLine("a1", "lookup", "파일 찾는 중")])
        sink.close()
        assert _bullets(client.updated[-1]) == ["따로 조사 돌리는 중", "lookup", "└ 파일 찾는 중"]

    def test_the_eta_set_before_the_card_exists_is_on_it(self, tmp_path: Path) -> None:
        client = StatusClient()
        sink = _sink(client, tmp_path)
        sink.set_eta("예상 1분")
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        sink.close()
        assert _bullets(client.posted[0]) == ["예상 1분", "파일 읽는 중"]

    def test_a_sink_without_a_card_ignores_card_calls(self) -> None:
        client = StatusClient()
        sink = StatusWithCardProgressSink(lambda: SlackAgentStatusProgressSink(client, "C1", "1.0"), None)
        sink.open(START_TEXT)
        sink.append(["x"])
        sink.set_eta("곧")
        sink.fail()
        sink.close()
        assert client.status_calls == ["processing", "active"]
        assert client.posted == []
