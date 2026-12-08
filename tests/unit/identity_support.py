"""Bot identity for tests, with fixed values and no Slack lookup.

`SlackBotIdentity` gets its identity from `auth_test`. Tests that check something
other than the judgment do not care about that lookup, so a minimal double
returns the value directly.
"""

from __future__ import annotations

from typing import Any

from slack_cli_agent.slack.identity import BotIdentity, SlackBotIdentity


class _FixedAuthClient:
    def __init__(self, user_id: str, bot_id: str, team_id: str) -> None:
        self._result = {"ok": True, "user_id": user_id, "bot_id": bot_id, "team_id": team_id}

    def auth_test(self, **kwargs: Any) -> dict[str, Any]:
        return self._result


def fake_identity(
    user_id: str = "U_BOT", bot_id: str = "B_BOT", team_id: str = "T_TEAM",
) -> BotIdentity:
    return SlackBotIdentity(_FixedAuthClient(user_id, bot_id, team_id))
