"""BlockedToolSelfHeal: 관리채널 별도 스레드 알림과 해소 턴 게시, 중복 억제."""

from __future__ import annotations

from pathlib import Path

from slack_cli_agent.engine.transcript import BlockedToolCall
from slack_cli_agent.observability.blocked_selfheal import (
    BlockedToolSelfHeal,
    HealOutcome,
    summarize_input,
)

CHANNEL = "C-TROUBLE"


class FakePoster:
    def __init__(self) -> None:
        self.posts: list[tuple[str, str, str]] = []
        self._seq = 0

    def __call__(self, channel: str, thread_ts: str, text: str, rich: bool) -> str | None:
        self._seq += 1
        ts = f"{self._seq}.0"
        self.posts.append((channel, thread_ts, text))
        return thread_ts or ts


def _heal(outcome: HealOutcome | None):
    calls: list[str] = []

    def run(prompt: str) -> HealOutcome | None:
        calls.append(prompt)
        return outcome

    run.calls = calls  # type: ignore[attr-defined]
    return run


def _svc(tmp_path: Path, poster: FakePoster, heal, *, now=lambda: 1000.0) -> BlockedToolSelfHeal:
    return BlockedToolSelfHeal(
        troubleshoot_channel=CHANNEL,
        post=poster,
        permalink=lambda ch, ts: f"https://slack/{ch}/{ts}",
        channel_name=lambda ch: "원채널",
        heal=heal,
        state_path=tmp_path / "state.json",
        now=now,
    )


def _blocked(tool: str, reason: str, *, resolved: bool = False, tool_input=None) -> BlockedToolCall:
    return BlockedToolCall(tool=tool, tool_input=tool_input or {"command": "x"}, reason=reason, resolved=resolved)


def test_summarize_input_masks_tokens_and_truncates() -> None:
    out = summarize_input({"content": "xoxb-1234567890abcdef", "path": "/a/b"})
    assert "xoxb-1234567890abcdef" not in out
    assert "/a/b" in out
    long = summarize_input({"command": "y" * 1000}, limit=50)
    assert len(long) <= 60


def test_resolved_blocks_do_not_alert(tmp_path: Path) -> None:
    poster = FakePoster()
    _svc(tmp_path, poster, _heal(HealOutcome("ok"))).handle(
        [_blocked("Bash", "hook denied", resolved=True)], origin_channel="C1", origin_ts="9.9",
    )
    assert poster.posts == []


def test_new_block_posts_parent_then_heal_into_thread(tmp_path: Path) -> None:
    poster = FakePoster()
    heal = _heal(HealOutcome("deny rule 를 고쳤고 재실행이 통과했다"))
    _svc(tmp_path, poster, heal).handle(
        [_blocked("Write", "Claude requested permissions to use Write")],
        origin_channel="C1", origin_ts="9.9",
    )
    assert len(poster.posts) == 2
    parent_ch, parent_thread, parent_text = poster.posts[0]
    assert parent_ch == CHANNEL and parent_thread == ""
    assert "Write" in parent_text
    assert "https://slack/C1/9.9" in parent_text
    assert "원채널" in parent_text
    reply_ch, reply_thread, reply_text = poster.posts[1]
    assert reply_ch == CHANNEL and reply_thread == "1.0"
    assert "통과했다" in reply_text
    assert len(heal.calls) == 1  # type: ignore[attr-defined]


def test_same_block_within_window_appends_to_thread_without_new_heal(tmp_path: Path) -> None:
    poster = FakePoster()
    heal = _heal(HealOutcome("고침"))
    svc = _svc(tmp_path, poster, heal)
    args = {"origin_channel": "C1", "origin_ts": "9.9"}
    svc.handle([_blocked("Write", "requested permissions to use Write")], **args)
    svc.handle([_blocked("Write", "requested permissions to use Write")], **args)
    recurrence = [p for p in poster.posts if p[1] == "1.0"]
    # First heal reply + one recurrence note, both into the original parent thread.
    assert len(recurrence) == 2
    assert "2" in recurrence[-1][2]
    parents = [p for p in poster.posts if p[1] == ""]
    assert len(parents) == 1  # no second top-level alert
    assert len(heal.calls) == 1  # type: ignore[attr-defined]


def test_expired_window_opens_new_thread(tmp_path: Path) -> None:
    poster = FakePoster()
    clock = {"t": 1000.0}
    svc = _svc(tmp_path, poster, _heal(HealOutcome("고침")), now=lambda: clock["t"])
    block = [_blocked("Write", "requested permissions to use Write")]
    svc.handle(block, origin_channel="C1", origin_ts="9.9")
    clock["t"] = 1000.0 + 3600.0 + 1
    svc.handle(block, origin_channel="C1", origin_ts="9.9")
    parents = [p for p in poster.posts if p[1] == ""]
    assert len(parents) == 2


def test_heal_turn_own_blocks_reported_in_thread_not_new_alert(tmp_path: Path) -> None:
    poster = FakePoster()
    outcome = HealOutcome("시도함", blocked=(_blocked("Bash", "hook denied"),))
    _svc(tmp_path, poster, _heal(outcome)).handle(
        [_blocked("Write", "requested permissions to use Write")],
        origin_channel="C1", origin_ts="9.9",
    )
    parents = [p for p in poster.posts if p[1] == ""]
    assert len(parents) == 1  # the heal-turn block made no second top-level alert
    in_thread = [p[2] for p in poster.posts if p[1] == "1.0"]
    assert any("해소 턴" in t and "Bash" in t for t in in_thread)


def test_empty_channel_disables(tmp_path: Path) -> None:
    poster = FakePoster()
    svc = BlockedToolSelfHeal(
        troubleshoot_channel="", post=poster, permalink=lambda c, t: "", channel_name=lambda c: "",
        heal=_heal(HealOutcome("x")), state_path=tmp_path / "s.json",
    )
    svc.handle([_blocked("Write", "requested permissions to use Write")], origin_channel="C1", origin_ts="9")
    assert poster.posts == []
