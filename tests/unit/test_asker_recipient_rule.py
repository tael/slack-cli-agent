"""AskerSection carries the recipient-marker rule and peer-bot guidance."""

from typing import cast

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.prompt.sections import RECIPIENT_RULE, AskerSection, CompositionContext


class _Lib:
    def text(self, name, keep_slots=()):
        return ""


class _Ctx:
    def __init__(self, owner, bot=False):
        self.is_owner = owner
        self.asker_is_bot = bot
        self.asker_name = "누구"
        self.asker_id = "U1"
        # The section reads principal.delegated to pick the bot note.
        self.principal = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL,
                                   is_direct_message=False)

    def _library_or_raise(self):
        return _Lib()


def _ctx(owner: bool, bot: bool = False) -> CompositionContext:
    return cast(CompositionContext, _Ctx(owner, bot))


def test_owner_turn_carries_recipient_rules_and_paired_bot():
    out = AskerSection(peer_bot_ids=frozenset({"U0PEER"})).render(_ctx(True))
    assert "[[RECIPIENT:ASKER]]" in out
    assert "<@U0PEER>" in out
    assert out.endswith(RECIPIENT_RULE)


def test_the_recipient_rule_is_loaded_on_another_persons_turn_too():
    out = AskerSection().render(_ctx(False))
    assert "[[RECIPIENT:OWNER]]" in out
    assert "함께 운영하는 봇" not in out


def test_without_a_partner_bot_no_partner_bot_line_is_loaded():
    out = AskerSection().render(_ctx(True))
    assert "함께 운영하는 봇" not in out
    assert "[[RECIPIENT:BOT:" in out
