"""Only bots a channel names explicitly count as operator."""
from slack_cli_agent.config.channel import ChannelConfig, is_channel_operator


def test_bot_counts_only_when_named_in_operator_bots():
    cfg = ChannelConfig.from_dict("C1", {"operators": ["*"], "operator_bots": ["UBOT"]})
    assert is_channel_operator(cfg, "UBOT", is_bot=True)
    assert not is_channel_operator(cfg, "UOTHER", is_bot=True)


def test_star_and_operators_never_cover_bots():
    cfg = ChannelConfig.from_dict("C1", {"operators": ["*", "UBOT"]})
    assert not is_channel_operator(cfg, "UBOT", is_bot=True)
    assert is_channel_operator(cfg, "UHUMAN", is_bot=False)


def test_controller_named_only_in_operator_bots_is_operator():
    # A controller bot has is_bot=False; being only in operator_bots (not operators) still makes it an operator.
    cfg = ChannelConfig.from_dict("C1", {"operator_bots": ["UCTRL"], "operator_full": True})
    assert is_channel_operator(cfg, "UCTRL", is_bot=False)
    assert not is_channel_operator(cfg, "UOTHER", is_bot=False)
