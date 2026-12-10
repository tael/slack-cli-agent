from slack_cli_agent.guard.base import GuardContext
from slack_cli_agent.guard.mentions import HumanMentionGuard


def _guard() -> HumanMentionGuard:
    return HumanMentionGuard(is_bot=lambda u: u == "B1", display_name=lambda u: {"U1": "태일"}.get(u, ""))


def test_human_mention_becomes_name() -> None:
    r = _guard().apply("<@U1> 확인했습니다. `<@U1>` 예시", GuardContext())
    assert r.body == "태일 확인했습니다. `<@U1>` 예시"


def test_bot_mention_kept() -> None:
    r = _guard().apply("<@B1> 검토 부탁", GuardContext())
    assert not r.changed
