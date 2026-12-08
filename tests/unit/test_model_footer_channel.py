"""Per-channel model footer switch (channels.json model_footer)."""

from slack_cli_agent.config.channel import ChannelConfig


def test_default_value_attaches_footer() -> None:
    assert ChannelConfig.from_dict("C1", {"name": "a"}).model_footer is True


def test_false_turns_it_off() -> None:
    assert ChannelConfig.from_dict("C1", {"name": "a", "model_footer": False}).model_footer is False
