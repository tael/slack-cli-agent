
from __future__ import annotations

import json
import unicodedata
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from slack_cli_agent.core.application import Application
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.engine.transcript import BlockedToolCall
from slack_cli_agent.guard.hookkit import GUARD_LOG_FILE, GUARD_TAG
from slack_cli_agent.observability.blocked_selfheal import BlockedToolSelfHeal
from slack_cli_agent.observability.guard_deny_notify import (
    CUT_MARK,
    OFF_ENV,
    GuardDenyNotifier,
    clip,
)


class FakePost:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.blocks: list[list[dict]] = []

    def __call__(self, thread_ts: str, text: str, blocks: list[dict]) -> str | None:
        self.calls.append((thread_ts, text))
        self.blocks.append(blocks)
        return thread_ts or f"{len(self.calls)}.0"


def _texts(blocks: list[dict]) -> list[str]:
    """Every visible string in the payload, one per block element."""
    out: list[str] = []
    for block in blocks:
        if block["type"] == "header":
            out.append(block["text"]["text"])
        elif block["type"] == "section":
            if "text" in block:
                out.append(block["text"]["text"])
            out.extend(f["text"] for f in block.get("fields", []))
        elif block["type"] == "context":
            out.extend(e["text"] for e in block["elements"])
        elif block["type"] == "rich_text":
            out.extend(e["text"] for pre in block["elements"] for e in pre["elements"])
    return out


def _all(blocks: list[dict]) -> str:
    return "\n".join(_texts(blocks))


def _line(
    decision: str = "deny", *, session: str = "s1", guard: str = "g1", reason: str = "막힘",
    input_summary: str | None = None, rule_id: str = "",
) -> str:
    rec = {
        "time": "2026-12-08T10:00:00+0900", "session": session, "guard": guard,
        "tool": "Bash", "decision": decision, "reason": reason,
    }
    if input_summary is not None:
        rec["input_summary"] = input_summary
    if rule_id:
        rec["rule_id"] = rule_id
    return json.dumps(rec, ensure_ascii=False) + "\n"


def _append(path: Path, *lines: str) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.writelines(lines)


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 12, 8, 10, 0, tzinfo=KST).timestamp()

    def __call__(self) -> float:
        return self.t


def _make(
    tmp_path: Path, env: dict[str, str] | None = None, post: FakePost | None = None,
):
    log = tmp_path / GUARD_LOG_FILE
    log.write_text(_line(guard="old"), encoding="utf-8")
    post = post or FakePost()
    clock = Clock()
    notifier = GuardDenyNotifier(
        state_dir=tmp_path, post=post, now=clock, env=env or {},
    )
    notifier.tick()  # first run only records the end offset
    return notifier, post, clock, log


def _rejection_ts(day: int, hour: int = 10) -> float:
    return datetime(2026, 12, day, hour, 0, tzinfo=KST).timestamp()


def test_same_day_rejections_post_nothing(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path)
    for _ in range(5):
        _append(log, _line())
        clock.t += 3600
        notifier.tick()
    assert post.calls == []


def test_next_day_posts_exactly_one_summary(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path)
    _append(log, _line(guard="a", session="s1"), _line(guard="a", session="s2"), _line("error", guard="b"))
    notifier.tick()
    clock.t = _rejection_ts(9, 8)
    notifier.tick()
    assert post.calls == []  # before the send time
    clock.t = _rejection_ts(9, 9)
    notifier.tick()
    notifier.tick()
    assert len(post.calls) == 1
    thread, text = post.calls[0]
    assert thread == "" and text == "가드 거부 일일 요약 2026-12-08 : 거부 3건 · 가드 2종 · 세션 2개"
    shown = _all(post.blocks[0])
    assert "*a* · 2건 · 세션 2개" in shown and "오류(통과됨) 1건" in shown


def test_restart_same_day_does_not_resend(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path)
    _append(log, _line())
    notifier.tick()
    clock.t = _rejection_ts(9, 10)
    notifier.tick()
    assert len(post.calls) == 1
    again = GuardDenyNotifier(state_dir=tmp_path, post=post, now=clock, env={})
    again.tick()
    clock.t += 600
    again.tick()
    assert len(post.calls) == 1
    assert json.loads((tmp_path / "guard_deny_notify.json").read_text())["last_sent"] == "2026-12-08"


def test_restart_keeps_the_tally_until_the_boundary(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path)
    _append(log, _line())
    notifier.tick()
    again = GuardDenyNotifier(state_dir=tmp_path, post=post, now=clock, env={})
    _append(log, _line())
    again.tick()
    clock.t = _rejection_ts(9, 9)
    again.tick()
    assert "거부 2건" in post.calls[0][1]


def test_off_switch_posts_no_summary(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path, env={OFF_ENV: "0"})
    _append(log, _line())
    notifier.tick()
    clock.t = _rejection_ts(10, 12)
    notifier.tick()
    assert post.calls == []
    assert not (tmp_path / "guard_deny_notify.json").exists()


def test_day_without_rejections_posts_nothing(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path)
    _append(log, _line("context"), _line("rewrite"), _line(reason="x"))
    notifier.tick()
    clock.t = _rejection_ts(9, 12)
    notifier.tick()
    assert len(post.calls) == 1
    clock.t = _rejection_ts(10, 12)
    notifier.tick()
    clock.t = _rejection_ts(11, 12)
    notifier.tick()
    assert len(post.calls) == 1


def test_first_startup_does_not_count_past_records(tmp_path: Path) -> None:
    notifier, post, clock, _ = _make(tmp_path)
    clock.t = _rejection_ts(9, 12)
    notifier.tick()
    assert post.calls == []


def test_truncated_file_rewinds_offset_so_next_item_is_counted(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path)
    log.write_text(_line(guard="n"), encoding="utf-8")
    notifier.tick()
    clock.t = _rejection_ts(9, 12)
    notifier.tick()
    assert "거부 1건" in post.calls[0][1]


def test_send_time_is_configurable_by_env(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path, env={"SCA_GUARD_DENY_SUMMARY_AT": "00:00"})
    _append(log, _line())
    notifier.tick()
    clock.t = _rejection_ts(9, 0)
    notifier.tick()
    assert len(post.calls) == 1


def test_summary_redacts_secrets_escapes_and_fits_block_limits(tmp_path: Path) -> None:
    secret = "xoxb" + "-123456789012-abcdefghijklmnop"
    notifier, post, clock, log = _make(tmp_path)
    long = _line(reason=f"<!channel> {secret} " + "사 " * 3000, guard="가" * 400)
    _append(log, long, long)  # most denies, so it is listed rather than folded
    for i in range(15):
        _append(log, _line(guard=f"g{i}"))
    notifier.tick()
    clock.t = _rejection_ts(9, 9)
    notifier.tick()
    shown = _all(post.blocks[0])
    assert secret not in shown and "<!channel>" not in shown and "&lt;!channel&gt;" in shown
    blocks = post.blocks[0]
    assert len(blocks) <= 50 and len(blocks[0]["text"]["text"]) <= 150
    assert all(len(b.get("text", {}).get("text", "")) <= 3000 for b in blocks if b["type"] == "section")
    assert "외 6종 · 6건" in shown


def test_admin_send_failure_falls_over_to_owner_dm() -> None:
    dm: list[str] = []

    class FailingPublisher:
        def post(self, *args: object, **kwargs: object) -> str | None:
            raise RuntimeError("slack down")

    fake = SimpleNamespace(
        _profile=SimpleNamespace(troubleshoot_channel="C-ADMIN"),
        publisher=lambda: FailingPublisher(),
        _post_owner_dm=lambda text, blocks=None: dm.append(text),
    )
    assert Application._post_admin_threaded(fake, "", "본문") is None  # type: ignore[arg-type]
    assert dm == ["본문"]


def test_empty_admin_channel_goes_to_owner_dm() -> None:
    dm: list[str] = []
    fake = SimpleNamespace(
        _profile=SimpleNamespace(troubleshoot_channel=""),
        publisher=lambda: None,
        _post_owner_dm=lambda text, blocks=None: dm.append(text),
    )
    Application._post_admin_threaded(fake, "", "본문")  # type: ignore[arg-type]
    assert dm == ["본문"]


def test_blocked_selfheal_excludes_guard_tag_items(tmp_path: Path) -> None:
    posts: list[str] = []
    heals: list[str] = []
    def post(ch: str, th: str, text: str, rich: bool) -> str:
        posts.append(text)
        return "1.0"

    svc = BlockedToolSelfHeal(
        troubleshoot_channel="C-T",
        post=post,
        permalink=lambda ch, ts: "",
        channel_name=lambda ch: "원채널",
        heal=lambda prompt: heals.append(prompt),  # type: ignore[arg-type, return-value]
        state_path=tmp_path / "s.json",
    )
    call = BlockedToolCall(
        tool="Bash", tool_input={"command": "x"},
        reason="막힘" + GUARD_TAG.format(name="g1"), resolved=False,
    )
    svc.handle([call], origin_channel="C1", origin_ts="1.0")
    assert posts == [] and heals == []


def test_a_closed_span_cut_at_a_space_inside_it_keeps_its_backticks_even() -> None:
    out = clip("가" * 380 + "`pip install foo`에서는금지됨", 400)
    assert out.count("`") % 2 == 0, out[-40:]


def test_a_cut_line_never_exceeds_the_cap() -> None:
    assert len(clip("x" * 500, 400)) <= 400
    assert len(clip("`" * 50, 30)) <= 30


def test_a_cut_inside_a_fenced_block_leaves_no_stray_backticks() -> None:
    out = clip("설명\n```\n" + "a" * 500 + "\n```", 400)
    assert "`" not in out, out[:40]


def test_a_leading_backtick_does_not_wipe_the_text() -> None:
    out = clip("`" + "a" * 500, 400)
    assert out.count("a") > 300


def test_an_uncut_line_with_an_unmatched_backtick_is_balanced() -> None:
    # The input summary arrives already cut upstream at the same cap, so a line
    # short enough to skip the cut can still end inside a code span.
    out = clip("command=echo `" + "a" * 286, 300)
    assert out.count("`") % 2 == 0


def _kept(text: str, limit: int) -> str:
    out = clip(text, limit)
    assert len(out) <= limit
    assert out.endswith(CUT_MARK)
    return out[: -len(CUT_MARK)]


def test_nfd_hangul_is_not_cut_inside_a_syllable() -> None:
    text = unicodedata.normalize("NFD", "한" * 200)
    for limit in range(20, 60):
        kept = _kept(text, limit)
        assert text.startswith(kept)
        assert unicodedata.normalize("NFC", kept) == "한" * (len(kept) // 3)
        assert len(kept) % 3 == 0


def test_zwj_emoji_sequence_is_not_split() -> None:
    zwj = chr(0x200D)
    family = zwj.join(chr(code) for code in (0x1F468, 0x1F469, 0x1F467))
    text = family * 40
    for limit in range(20, 60):
        kept = _kept(text, limit)
        assert kept.count(family) * len(family) == len(kept)


def test_combining_accent_is_not_separated_from_its_base() -> None:
    text = "e\u0301" * 200
    for limit in range(20, 60):
        assert len(_kept(text, limit)) % 2 == 0


def test_variation_selector_and_skin_tone_stay_with_their_base() -> None:
    for unit in (chr(0x2764) + chr(0xFE0F), chr(0x1F44D) + chr(0x1F3FD)):
        text = unit * 100
        for limit in range(20, 40):
            assert len(_kept(text, limit)) % 2 == 0


def test_plain_ascii_clip_is_unchanged() -> None:
    assert clip("x" * 500, 400) == "x" * (400 - len(CUT_MARK)) + CUT_MARK


def test_admin_post_with_blocks_uses_post_blocks_and_dm_fallback_keeps_blocks() -> None:
    sent: list[tuple[str, list[dict]]] = []
    dm: list[tuple[str, list[dict] | None]] = []

    class Publisher:
        def post_blocks(self, channel: str, thread_ts: str, text: str, blocks: list[dict]) -> str | None:
            sent.append((channel, blocks))
            return "9.0"

    class FailingPublisher:
        def post_blocks(self, *args: object) -> str | None:
            raise RuntimeError("slack down")

    blocks = [{"type": "divider"}]
    ok: Any = SimpleNamespace(
        _profile=SimpleNamespace(troubleshoot_channel="C-ADMIN"), publisher=lambda: Publisher(),
        _post_owner_dm=lambda text, b=None: dm.append((text, b)),
    )
    assert Application._post_admin_threaded(ok, "1.0", "폴백", blocks) == "9.0"
    assert sent == [("C-ADMIN", blocks)] and dm == []
    bad: Any = SimpleNamespace(
        _profile=SimpleNamespace(troubleshoot_channel="C-ADMIN"), publisher=lambda: FailingPublisher(),
        _post_owner_dm=lambda text, b=None: dm.append((text, b)),
    )
    assert Application._post_admin_threaded(bad, "", "폴백", blocks) is None
    assert dm == [("폴백", blocks)]


def _summary_of(tmp_path: Path, *reasons: str) -> str:
    notifier, post, clock, log = _make(tmp_path)
    _append(log, *(_line(reason=r) for r in reasons))
    notifier.tick()
    clock.t = _rejection_ts(9, 9)
    notifier.tick()
    return _all(post.blocks[0])


def test_summary_shows_the_most_frequent_reason_with_counts(tmp_path: Path) -> None:
    shown = _summary_of(tmp_path, "토큰 상한 120000", "경과 시간 61초", "경과 시간 75초", "경과 시간 90초")
    assert "경과 시간 61초" in shown and "토큰 상한" not in shown
    assert "이 사유 3건 · 그 외 사유 1건" in shown


def test_reasons_are_counted_by_rule_id_even_when_the_wording_changes(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path)
    _append(
        log,
        *[_line(reason="CI 옛 안내", rule_id="ci_wait")] * 2,
        *[_line(reason="CI 새 안내", rule_id="ci_wait")] * 3,
        _line(reason="루프 안내", rule_id="wait_loop"),
    )
    notifier.tick()
    clock.t = _rejection_ts(9, 9)
    notifier.tick()
    shown = _all(post.blocks[0])
    assert "이 사유 5건 · 그 외 사유 1건" in shown
    assert "규칙별 : ci_wait 5건 · wait_loop 1건" in shown


def test_reasons_differing_only_in_numbers_are_one(tmp_path: Path) -> None:
    shown = _summary_of(tmp_path, "경과 1,200초 초과", "경과 45.5초 초과")
    assert "경과 1,200초 초과" in shown and "이 사유" not in shown


def test_stored_reasons_are_bounded(tmp_path: Path) -> None:
    notifier, _, _, log = _make(tmp_path)
    _append(log, *(_line(reason="사유 " + "가" * i) for i in range(1, 60)))
    notifier.tick()
    state = json.loads((tmp_path / "guard_deny_notify.json").read_text())
    assert len(state["days"]["2026-12-08"]["guards"]["g1"]["reasons"]) == 20


@pytest.mark.parametrize("added", [0, 2])
def test_old_state_with_a_single_reason_is_still_read(tmp_path: Path, added: int) -> None:
    notifier, post, clock, log = _make(tmp_path)
    path = tmp_path / "guard_deny_notify.json"
    state = json.loads(path.read_text())
    old = {"count": 3, "errors": 0, "reason": "옛 사유", "sessions": ["s0"]}
    state["days"] = {"2026-12-08": {"guards": {"g1": old}}}
    path.write_text(json.dumps(state), encoding="utf-8")
    _append(log, *[_line(reason="새 사유")] * added)
    notifier.tick()
    clock.t = _rejection_ts(9, 9)
    notifier.tick()
    shown = _all(post.blocks[0])
    assert ("새 사유" if added else "옛 사유") in shown
