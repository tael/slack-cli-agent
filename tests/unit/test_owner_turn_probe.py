"""tools/owner-turn-probe.py: --set overrides profile settings for this run only."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.ports import HandleOutcome

_SPEC = importlib.util.spec_from_file_location(
    "owner_turn_probe", Path(__file__).resolve().parents[2] / "tools" / "owner-turn-probe.py"
)
assert _SPEC and _SPEC.loader
probe = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(probe)

EXAMPLE = Path(__file__).resolve().parents[2] / "profiles" / "example.example.json"


def _profile() -> Profile:
    return Profile.from_dict(json.loads(EXAMPLE.read_text(encoding="utf-8")))


class Test_SetParsing:
    def test_json_value_keeps_its_type(self) -> None:
        got = probe.parse_set_options(["a=true", "b=12", "c=1.5", "d=[1,2]"])
        assert got == {"a": True, "b": 12, "c": 1.5, "d": [1, 2]}

    def test_non_json_is_a_string(self) -> None:
        assert probe.parse_set_options(["name=hello world"]) == {"name": "hello world"}

    def test_value_with_an_equals_sign_is_split_only_at_the_first_one(self) -> None:
        assert probe.parse_set_options(["q=a=b"]) == {"q": "a=b"}

    def test_same_key_later_wins(self) -> None:
        assert probe.parse_set_options(["a=1", "a=2"]) == {"a": 2}

    @pytest.mark.parametrize("bad", ["novalue", "=1"])
    def test_exits_when_key_or_equals_sign_missing(self, bad: str) -> None:
        with pytest.raises(SystemExit):
            probe.parse_set_options([bad])


class Test_OverrideApplication:
    def test_overrides_existing_key_and_adds_new_key(self) -> None:
        out = probe.apply_setting_overrides(_profile(), {"plan_intake": True, "intake_ack_after_sec": 12})
        assert out.settings_override["plan_intake"] is True
        assert out.settings_override["intake_ack_after_sec"] == 12

    def test_source_profile_is_unchanged(self) -> None:
        base = _profile()
        before = dict(base.settings_override)
        probe.apply_setting_overrides(base, {"plan_intake": True})
        assert dict(base.settings_override) == before

    def test_empty_override_returns_same_profile(self) -> None:
        base = _profile()
        assert probe.apply_setting_overrides(base, {}) is base


class Test_ExitCode:
    def test_successful_turn_exits_zero(self) -> None:
        assert probe.exit_code_for(HandleOutcome(ok=True)) == 0

    def test_failed_turn_exits_nonzero(self) -> None:
        assert probe.exit_code_for(HandleOutcome(ok=False, failure="engine")) != 0

    def test_silent_turn_is_not_a_failure(self) -> None:
        assert probe.exit_code_for(HandleOutcome(ok=True, silent=True)) == 0
