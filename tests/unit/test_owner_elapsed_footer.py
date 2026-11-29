"""owner_elapsed_footer: owner turns always end with the elapsed-time line."""

from __future__ import annotations

from pathlib import Path

import pytest

from test_pipeline import FakePublisher, build_pipeline, make_ctx, ok_response

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.slack.publisher import MessagePublisher

PROFILES = Path(__file__).resolve().parents[2] / "profiles"
ELAPSED = "> 걸린 시간 : "


class ElapsedPublisher(FakePublisher):
    def apply_elapsed_footer(self, body: str, rich: bool, *, elapsed: float | None) -> str:
        return MessagePublisher.apply_elapsed_footer(self, body, rich, elapsed=elapsed)

    def apply_elapsed_model_line(self, body: str, model: str, rich: bool) -> str:
        return MessagePublisher.apply_elapsed_model_line(self, body, model, rich)

    def apply_stats_footer(self, body, model, rich, *, elapsed, effort, usage) -> str:
        return MessagePublisher.apply_stats_footer(
            self, body, model, rich, elapsed=elapsed, effort=effort, usage=usage)


def _run(tmp_path: Path, *, user: str, option: bool, channel: ChannelConfig) -> str:
    pipeline, deps = build_pipeline(
        responses=[ok_response()], tmp_path=tmp_path, publisher=ElapsedPublisher(),
        channels={"C1": channel}, owner_elapsed_footer=option,
    )
    pipeline.handle(make_ctx(user=user))
    return deps["publisher"].posted[0]["text"]


def test_기본값은_False(tmp_path: Path) -> None:
    (tmp_path / "봇.json").write_text(
        '{"name":"봇","display_name":"봇","primary_engine":{"type":"claude","binary":"/x","model":"m",'
        '"model_owner":"m"},"state_dir":"~/s","work_root":"/w","launch_label":"l",'
        '"owner_user_id":"U1","troubleshoot_channel":"C1"}', encoding="utf-8")
    assert Profile.load("봇", [tmp_path]).owner_elapsed_footer is False


def test_shinji_json_은_True() -> None:
    # profiles/*.json is gitignored, so CI has no shinji.json.
    if not (PROFILES / "shinji.json").exists():
        pytest.skip("local-only profile")
    assert Profile.load("shinji", [PROFILES]).owner_elapsed_footer is True


def test_소유자_턴은_stats_footer_꺼진_채널에서도_걸린_시간이_붙는다(tmp_path: Path) -> None:
    ch = ChannelConfig(channel_id="C1", model_footer=False, rich=True)
    text = _run(tmp_path, user="UOWNER", option=True, channel=ch)
    assert text.count(ELAPSED) == 1 and text.endswith("초")


def test_비소유자_턴은_붙지_않는다(tmp_path: Path) -> None:
    ch = ChannelConfig(channel_id="C1", model_footer=False, rich=True)
    assert ELAPSED not in _run(tmp_path, user="U_OTHER", option=True, channel=ch)


def test_옵션이_꺼져_있으면_붙지_않는다(tmp_path: Path) -> None:
    ch = ChannelConfig(channel_id="C1", model_footer=False, rich=True)
    assert ELAPSED not in _run(tmp_path, user="UOWNER", option=False, channel=ch)


def test_모델_푸터_채널은_걸린_시간이_모델_줄_위에_온다(tmp_path: Path) -> None:
    ch = ChannelConfig(channel_id="C1", rich=True)
    text = _run(tmp_path, user="UOWNER", option=True, channel=ch)
    assert text.count(ELAPSED) == 1
    assert text.index(ELAPSED) < text.index("> 주 실행모델 : ")


def test_stats_footer_채널에서는_한_번만_나온다(tmp_path: Path) -> None:
    ch = ChannelConfig(channel_id="C1", stats_footer=True, rich=True)
    text = _run(tmp_path, user="UOWNER", option=True, channel=ch)
    assert text.count(ELAPSED) == 1
