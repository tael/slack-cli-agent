"""Bot posts do not override username.

With username set, Slack stores the post as a bot_message without user. Mixed in one thread with posts the same bot
made without username (under the bot user's name), the same sender looks like two. The bot user's non-English name is
already set via users.profile.set, so there is no reason to override.
"""

from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "slack_cli_agent"
_POSTING = re.compile(r'''(username\s*=|["']username["']\s*[:\]])''')


def test_슬랙_게시_코드에_username_덮어쓰기가_없다() -> None:
    hits = []
    for path in SRC.rglob("*.py"):
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]
            if _POSTING.search(code) and "get(" not in code:
                hits.append(f"{path.relative_to(SRC)}:{no}: {line.strip()}")
    assert not hits, "username 덮어쓰기가 남아 있다:\n" + "\n".join(hits)


def test_진행_카드와_답변이_username_없이_게시된다() -> None:
    from slack_cli_agent.slack.progress import SlackProgressSink, SlackTaskCardProgressSink

    class Client:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        def chat_postMessage(self, **kw):
            self.calls.append(kw)
            return {"ts": "1.0"}

    for cls in (SlackProgressSink, SlackTaskCardProgressSink):
        c = Client()
        cls(c, "C1", "9.9", bot_display_name="구치파치").open("시작")
        assert "username" not in c.calls[0]
