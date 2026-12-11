from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.errors import ConfigError

SRC = Path(__file__).resolve().parents[2] / "src/slack_cli_agent"

#: Names of bots that run this package today. Shared code must read them from a profile.
KNOWN_BOT_NAMES = re.compile(r"마메치|데이전트|구치파치|신지|아스카|아오이|아야나미|이카리|오야지치")

#: Describes the original repository the package was ported from, not a running bot.
PORTING_RECORD = {"observability/mametchi_kinds.py"}


def _profile(tmp_path: Path, **extra: Any) -> Profile:
    return Profile.from_dict({
        "name": "bot",
        "state_dir": str(tmp_path),
        "primary_engine": {"type": "claude", "binary": "/usr/bin/claude", "model": "m"},
        **extra,
    })


def test_names_default_to_none(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    assert (profile.call_names, profile.other_bot_names) == ((), ())


def test_names_are_read_from_the_profile(tmp_path: Path) -> None:
    profile = _profile(tmp_path, call_names=["신지"], other_bot_names=["아스카", " 레이 "])
    assert profile.call_names == ("신지",)
    assert profile.other_bot_names == ("아스카", "레이")


@pytest.mark.parametrize("value", ["신지", ["신지", ""], ["  "], [1]])
def test_a_blank_or_non_list_name_is_refused(tmp_path: Path, value: Any) -> None:
    with pytest.raises(ConfigError, match="call_names"):
        _profile(tmp_path, call_names=value)


def test_shared_code_names_no_running_bot() -> None:
    found = [
        f"{path.relative_to(SRC)}:{number}"
        for path in sorted(SRC.rglob("*.py"))
        if path.relative_to(SRC).as_posix() not in PORTING_RECORD
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if KNOWN_BOT_NAMES.search(line)
    ]
    assert found == []
