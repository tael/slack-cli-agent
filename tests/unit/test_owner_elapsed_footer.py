"""owner_elapsed_footer: owner turns always end with the elapsed-time line."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest
from pipeline_builders import FakePublisher, build_pipeline, make_ctx, ok_response

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.slack.publisher import MessagePublisher

PROFILES = Path(__file__).resolve().parents[2] / "profiles"
ELAPSED = "> 걸린 시간 : "


class ElapsedPublisher(FakePublisher):
    def apply_elapsed_footer(self, body: str, rich: bool, *, elapsed: float | None) -> str:
        return MessagePublisher.apply_elapsed_footer(cast(MessagePublisher, self), body, rich, elapsed=elapsed)

    def apply_elapsed_model_line(self, body: str, model: str, rich: bool) -> str:
        return MessagePublisher.apply_elapsed_model_line(cast(MessagePublisher, self), body, model, rich)

    def apply_stats_footer(self, body, model, rich, *, elapsed, effort, usage) -> str:
        return MessagePublisher.apply_stats_footer(
            cast(MessagePublisher, self), body, model, rich, elapsed=elapsed, effort=effort, usage=usage)


def _run(tmp_path: Path, *, user: str, option: bool, channel: ChannelConfig) -> str:
    pipeline, deps = build_pipeline(
        responses=[ok_response()], tmp_path=tmp_path, publisher=ElapsedPublisher(),
        channels={"C1": channel}, owner_elapsed_footer=option,
    )
    pipeline.handle(make_ctx(user=user))
    return deps["publisher"].posted[0]["text"]


def test_default_value_is_false(tmp_path: Path) -> None:
    (tmp_path / "봇.json").write_text(
        '{"name":"봇","display_name":"봇","primary_engine":{"type":"claude","binary":"/x","model":"m",'
        '"model_owner":"m"},"state_dir":"~/s","work_root":"/w","launch_label":"l",'
        '"owner_user_id":"U1","troubleshoot_channel":"C1"}', encoding="utf-8")
    assert Profile.load("봇", [tmp_path]).owner_elapsed_footer is False


def test_shinji_json_is_true() -> None:
    # profiles/*.json is gitignored, so CI has no shinji.json.
    if not (PROFILES / "shinji.json").exists():
        pytest.skip("local-only profile")
    assert Profile.load("shinji", [PROFILES]).owner_elapsed_footer is True


def test_owner_turn_gets_elapsed_time_even_in_channel_with_stats_footer_off(tmp_path: Path) -> None:
    ch = ChannelConfig(channel_id="C1", model_footer=False, rich=True)
    text = _run(tmp_path, user="UOWNER", option=True, channel=ch)
    assert text.count(ELAPSED) == 1 and text.endswith("초")


def test_not_attached_on_non_owner_turn(tmp_path: Path) -> None:
    ch = ChannelConfig(channel_id="C1", model_footer=False, rich=True)
    assert ELAPSED not in _run(tmp_path, user="U_OTHER", option=True, channel=ch)


def test_not_attached_when_option_is_off(tmp_path: Path) -> None:
    ch = ChannelConfig(channel_id="C1", model_footer=False, rich=True)
    assert ELAPSED not in _run(tmp_path, user="UOWNER", option=False, channel=ch)


def test_in_a_model_footer_channel_the_elapsed_time_comes_above_the_model_line(tmp_path: Path) -> None:
    ch = ChannelConfig(channel_id="C1", rich=True)
    text = _run(tmp_path, user="UOWNER", option=True, channel=ch)
    assert text.count(ELAPSED) == 1
    assert text.index(ELAPSED) < text.index("> 주 실행모델 : ")


def test_stats_footer_channel_shows_it_only_once(tmp_path: Path) -> None:
    ch = ChannelConfig(channel_id="C1", stats_footer=True, rich=True)
    text = _run(tmp_path, user="UOWNER", option=True, channel=ch)
    assert text.count(ELAPSED) == 1
