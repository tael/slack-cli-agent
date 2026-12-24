"""The bundled Langfuse hook keeps its old behavior when the bot passes no request time or trace id."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

from slack_cli_agent.core.intake_ack import HAIKU_SOURCE, AckOutcome, ack_record_path

_HOOK_ASSET = (
    Path(__file__).resolve().parents[2]
    / "src" / "slack_cli_agent" / "assets" / "engine" / "hooks" / "langfuse_hook.py.asset"
)
_TRANSCRIPT_START = "2026-01-01T00:10:00Z"
_TRACE_ID = "ab" * 16


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    for name in ("langfuse", "opentelemetry", "opentelemetry.trace"):
        monkeypatch.setitem(sys.modules, name, MagicMock())
    loader = importlib.machinery.SourceFileLoader("langfuse_hook_under_test", str(_HOOK_ASSET))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    monkeypatch.setattr(module, "STATE_DIR", tmp_path)
    monkeypatch.delenv("SCA_REQUEST_RECEIVED_AT", raising=False)
    monkeypatch.delenv("SCA_LANGFUSE_TRACE_ID", raising=False)
    return module


def _turn() -> SimpleNamespace:
    return SimpleNamespace(user_msg={"timestamp": _TRANSCRIPT_START})


def _transcript_start() -> datetime:
    return datetime(2026, 1, 1, 0, 10, tzinfo=UTC)


class TestWithoutBotEnv:
    def test_turn_start_is_the_first_transcript_row(self, hook: ModuleType) -> None:
        assert hook.get_turn_start_time(_turn()) == _transcript_start()

    def test_no_trace_id_is_adopted(self, hook: ModuleType) -> None:
        assert hook.get_bot_trace_id(_turn()) is None

    @pytest.mark.parametrize("raw", ["", "  ", "not-a-number", "nan", "1e999"])
    def test_a_bad_request_time_falls_back(
        self, hook: ModuleType, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        monkeypatch.setenv("SCA_REQUEST_RECEIVED_AT", raw)
        assert hook.get_turn_start_time(_turn()) == _transcript_start()

    @pytest.mark.parametrize("raw", ["", "xyz", "ab" * 15, "0" * 32])
    def test_a_bad_trace_id_is_ignored(
        self, hook: ModuleType, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        monkeypatch.setenv("SCA_LANGFUSE_TRACE_ID", raw)
        assert hook.get_bot_trace_id(_turn()) is None

    def test_a_trace_id_without_a_request_time_is_not_adopted(
        self, hook: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SCA_LANGFUSE_TRACE_ID", _TRACE_ID)
        assert hook.get_bot_trace_id(_turn()) is None

    def test_a_request_time_far_before_the_transcript_is_ignored(
        self, hook: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SCA_REQUEST_RECEIVED_AT", str(_transcript_start().timestamp() - 7200))
        assert hook.get_turn_start_time(_turn()) == _transcript_start()


class TestWithBotEnv:
    def test_a_close_request_time_and_trace_id_are_adopted_once(
        self, hook: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        received = _transcript_start().timestamp() - 5
        monkeypatch.setenv("SCA_REQUEST_RECEIVED_AT", str(received))
        monkeypatch.setenv("SCA_LANGFUSE_TRACE_ID", _TRACE_ID)
        assert hook.get_turn_start_time(_turn()).timestamp() == pytest.approx(received)
        assert hook.get_bot_trace_id(_turn()) == _TRACE_ID
        assert hook.get_bot_trace_id(_turn()) is None


class TestAckSidecar:
    @staticmethod
    def _collect(hook: ModuleType, tmp_path: Path, posted: bool, offset: float) -> tuple[list[str], dict[str, object]]:
        transcript = tmp_path / "s.jsonl"
        at = _transcript_start().timestamp() + offset
        record = AckOutcome(posted, at if posted else None, 1.5, source=HAIKU_SOURCE).record()
        ack_record_path(transcript).write_text(json.dumps(record), encoding="utf-8")
        tags, meta = hook.collect_ack_sidecar(transcript, _turn())
        return tags, meta

    @pytest.mark.parametrize("offset", [-5.0, 3.0])
    def test_an_ack_of_this_turn_is_tagged(self, hook: ModuleType, tmp_path: Path, offset: float) -> None:
        tags, meta = self._collect(hook, tmp_path, True, offset)
        assert tags == ["ack:posted"]
        assert meta == {"posted": True, "latency_sec": 1.5, "source": HAIKU_SOURCE}

    @pytest.mark.parametrize(("posted", "offset"), [(True, -600.0), (False, 3.0)])
    def test_an_older_or_skipped_ack_adds_nothing(
        self, hook: ModuleType, tmp_path: Path, posted: bool, offset: float,
    ) -> None:
        assert self._collect(hook, tmp_path, posted, offset) == ([], {})
