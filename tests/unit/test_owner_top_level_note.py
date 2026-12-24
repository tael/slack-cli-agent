"""The owner's top-level post carries the duty note up front, so the model does not answer silence first."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pipeline_builders import FakeChannels, build_pipeline, make_ctx, ok_response
from test_application import FakeSlackClient, write_profile

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.core.application import Application
from slack_cli_agent.prompt.composer import SystemPromptComposer
from slack_cli_agent.prompt.request_header import OWNER_TOP_LEVEL_DUTY_NOTE
from slack_cli_agent.prompt.sections import CompositionContext

OWNER = Principal(user_id="U_OWNER", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)
TOP = {"ts": "1700000001.000100", "thread_ts": "1700000001.000100"}
REPLY = {"ts": "1700000002.000100", "thread_ts": "1700000001.000100"}


def _composer(tmp_path: Path) -> tuple[SystemPromptComposer, Application]:
    app = Application(write_profile(tmp_path), FakeSlackClient())
    composer = app._composer()
    assert isinstance(composer, SystemPromptComposer)
    return composer, app


def _ctx(**kwargs: Any) -> CompositionContext:
    base: dict[str, Any] = {
        "principal": OWNER, "channel_mode": "default", "channel": "C1", "channel_slug": "alpha",
        "chat_level": "normal", "turn_tier": "owner", "request_header": True,
        "watch_out_dir": "/tmp/watch-out", "prompt": "고마워", "thread_ts": "1.1",
    }
    base.update(kwargs)
    return CompositionContext(**base)


def test_header_carries_the_note_only_on_a_flagged_turn(tmp_path: Path) -> None:
    composer, app = _composer(tmp_path)
    assert OWNER_TOP_LEVEL_DUTY_NOTE in composer.request_header(_ctx(owner_top_level=True))
    assert OWNER_TOP_LEVEL_DUTY_NOTE not in composer.request_header(_ctx())
    app.close()


def test_the_note_leaves_the_system_prompt_and_its_fingerprint_alone(tmp_path: Path) -> None:
    composer, app = _composer(tmp_path)
    flagged, plain = _ctx(owner_top_level=True), _ctx()
    assert composer.compose(flagged) == composer.compose(plain)
    assert composer.instruction_fingerprint(flagged) == composer.instruction_fingerprint(plain)
    app.close()


SILENCE_INTRO = "이 말은 너를 지목해 부른 것이 아니다"


def test_the_owner_top_level_turn_drops_the_rule_that_tells_it_to_stay_silent(tmp_path: Path) -> None:
    composer, app = _composer(tmp_path)
    assert SILENCE_INTRO not in composer.compose(_ctx(unaddressed=True, owner_top_level=True, request_header=False))
    app.close()


def test_an_unaddressed_turn_off_the_duty_keeps_the_silence_rule(tmp_path: Path) -> None:
    composer, app = _composer(tmp_path)
    assert SILENCE_INTRO in composer.compose(_ctx(unaddressed=True, request_header=False))
    app.close()


def test_the_duty_does_not_change_the_instruction_fingerprint(tmp_path: Path) -> None:
    composer, app = _composer(tmp_path)
    on = composer.instruction_fingerprint(_ctx(unaddressed=True, owner_top_level=True))
    assert on == composer.instruction_fingerprint(_ctx(unaddressed=True))
    app.close()


def test_the_note_still_lets_the_model_stay_silent_when_nothing_is_to_be_said() -> None:
    assert "[[침묵]]" in OWNER_TOP_LEVEL_DUTY_NOTE


def _flag(tmp_path: Path, config: ChannelConfig | None, **ctx_args: Any) -> bool:
    channels = FakeChannels({"C1": config} if config else {})
    pipeline, deps = build_pipeline(
        responses=[ok_response()], channels=channels, tmp_path=tmp_path,
    )
    pipeline.handle(make_ctx(**ctx_args))
    return bool(deps["composer"].contexts[-1].owner_top_level)


OPEN = ChannelConfig(channel_id="C1", name="c1", answer_top_level=True)


def test_owner_top_level_post_is_flagged(tmp_path: Path) -> None:
    assert _flag(tmp_path, OPEN, user="UOWNER", **TOP)


def test_owner_top_level_post_without_channel_config_is_flagged(tmp_path: Path) -> None:
    assert _flag(tmp_path, None, user="UOWNER", **TOP)


@pytest.mark.parametrize(
    ("config", "ctx_args"),
    [
        (OPEN, {"user": "UOWNER", **REPLY}),
        (OPEN, {"user": "U_OTHER", **TOP}),
        (OPEN, {"user": "UOWNER", "from_bot": True, **TOP}),
        (ChannelConfig(channel_id="C1", name="c1", answer_top_level=False), {"user": "UOWNER", **TOP}),
    ],
    ids=["thread_reply", "other_asker", "bot_message", "top_level_off"],
)
def test_other_turns_are_not_flagged(tmp_path: Path, config: ChannelConfig | None, ctx_args: dict[str, Any]) -> None:
    assert not _flag(tmp_path, config, **ctx_args)
