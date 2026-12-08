"""ChannelRegistry.register tests.

An already registered channel is not rewritten, except that a channel ID left
in the name slot by an earlier failed lookup is corrected once the real name arrives.
"""

from __future__ import annotations

import json
from pathlib import Path

from slack_cli_agent.config.channel import ChannelRegistry


def _read(path: Path, channel: str) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))[channel]


def test_registers_new_channel_and_returns_true(tmp_path: Path) -> None:
    path = tmp_path / "channels.json"
    registry = ChannelRegistry(path)

    assert registry.register("C1", "일반") is True
    assert _read(path, "C1")["name"] == "일반"


def test_uses_channel_id_as_name_when_no_name(tmp_path: Path) -> None:
    path = tmp_path / "channels.json"
    registry = ChannelRegistry(path)

    assert registry.register("C1", "") is True
    assert _read(path, "C1")["name"] == "C1"


def test_already_registered_channel_returns_false_and_does_not_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "channels.json"
    path.write_text(
        json.dumps({"C1": {"name": "손으로_정한이름", "mode": "default"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    registry = ChannelRegistry(path)

    assert registry.register("C1", "다른이름") is False
    assert _read(path, "C1")["name"] == "손으로_정한이름"


def test_corrects_to_actual_name_when_name_slot_is_channel_id(tmp_path: Path) -> None:
    path = tmp_path / "channels.json"
    path.write_text(
        json.dumps({"C1": {"name": "C1", "mode": "default"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    registry = ChannelRegistry(path)

    # # Not a new registration, so False (suppresses re-announcement), but the name is corrected.
    assert registry.register("C1", "일반") is False
    assert _read(path, "C1")["name"] == "일반"


def test_corrects_to_actual_name_when_name_slot_is_blank(tmp_path: Path) -> None:
    path = tmp_path / "channels.json"
    path.write_text(
        json.dumps({"C1": {"name": "", "mode": "default"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    registry = ChannelRegistry(path)

    assert registry.register("C1", "일반") is False
    assert _read(path, "C1")["name"] == "일반"


def test_if_the_name_to_correct_is_still_a_channel_id_it_is_not_touched(tmp_path: Path) -> None:
    path = tmp_path / "channels.json"
    path.write_text(
        json.dumps({"C1": {"name": "C1", "mode": "default"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    registry = ChannelRegistry(path)

    assert registry.register("C1", "C1") is False
    assert _read(path, "C1")["name"] == "C1"
