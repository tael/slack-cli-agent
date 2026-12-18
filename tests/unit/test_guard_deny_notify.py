
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from slack_cli_agent.core.application import Application
from slack_cli_agent.engine.transcript import BlockedToolCall
from slack_cli_agent.guard.hookkit import GUARD_LOG_FILE, GUARD_TAG
from slack_cli_agent.observability.blocked_selfheal import BlockedToolSelfHeal
from slack_cli_agent.observability.guard_deny_notify import (
    CUT_MARK,
    OFF_ENV,
    REASON_CHARS,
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


def _reason_of(blocks: list[dict]) -> str:
    return next(t for t in _texts(blocks) if t.startswith("*사유*\n")).split("\n", 1)[1]


def _code_of(blocks: list[dict]) -> list[str]:
    return [t for b in blocks if b["type"] == "rich_text" for t in _texts([b])]


def _line(
    decision: str = "deny", *, session: str = "s1", guard: str = "g1", reason: str = "막힘",
    input_summary: str | None = None,
) -> str:
    rec = {
        "time": "2026-12-08T10:00:00+0900", "session": session, "guard": guard,
        "tool": "Bash", "decision": decision, "reason": reason,
    }
    if input_summary is not None:
        rec["input_summary"] = input_summary
    return json.dumps(rec, ensure_ascii=False) + "\n"


def _append(path: Path, *lines: str) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.writelines(lines)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _make(
    tmp_path: Path, env: dict[str, str] | None = None, post: FakePost | None = None,
    plan_lookup: object | None = None,
):
    log = tmp_path / GUARD_LOG_FILE
    log.write_text(_line(guard="old"), encoding="utf-8")
    post = post or FakePost()
    clock = Clock()
    notifier = GuardDenyNotifier(
        state_dir=tmp_path, post=post, now=clock, env=env or {},
        plan_lookup=plan_lookup,  # type: ignore[arg-type]
    )
    notifier.tick()  # first run only records the end offset
    return notifier, post, clock, log


def test_new_rejection_goes_up_by_one(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line(reason="x" * 500))
    notifier.tick()
    assert len(post.calls) == 1
    thread, text = post.calls[0]
    assert thread == ""
    assert text == "가드 거부 : g1 · Bash"
    shown = _all(post.blocks[0])
    assert "g1" in shown and "Bash" in shown and "s1" in shown
    body = _reason_of(post.blocks[0])
    assert body.endswith(CUT_MARK) and len(body) <= REASON_CHARS


def test_denied_input_is_reported(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line(input_summary="command=pip install pypdf " + "y" * 400))
    notifier.tick()
    code = _code_of(post.blocks[0])
    assert len(code) == 1 and code[0].startswith("command=pip install pypdf")
    assert "y" * 300 not in code[0]


def test_input_absent_drops_the_line(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line())
    notifier.tick()
    assert _code_of(post.blocks[0]) == []


def test_recurrence_reports_the_input(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line(input_summary="command=brew install jq"))
    notifier.tick()
    _append(log, _line(input_summary="command=brew install fd"))
    notifier.tick()
    assert _code_of(post.blocks[1]) == ["command=brew install fd"]


def test_plan_present_attaches_background_and_goal(tmp_path: Path) -> None:
    plan = {"intent": "제안서를 PDF 로 만들어 올려 달라는 요청", "done_when": ["PDF 업로드"]}
    notifier, post, _, log = _make(tmp_path, plan_lookup=lambda session: plan if session == "s1" else None)
    _append(log, _line())
    notifier.tick()
    text = _all(post.blocks[0])
    assert "*배경* 제안서를 PDF 로 만들어 올려 달라는 요청" in text
    assert "*목표* PDF 업로드" in text
    assert post.blocks[0][-1]["type"] == "context"


def test_without_done_when_uses_output_item_as_goal(tmp_path: Path) -> None:
    plan = {"output": {"items": ["제안서 PDF 파일"]}, "ack": "올릴게요"}
    notifier, post, _, log = _make(tmp_path, plan_lookup=lambda _session: plan)
    _append(log, _line())
    notifier.tick()
    assert "*목표* 제안서 PDF 파일" in _all(post.blocks[0])
    assert "배경" not in _all(post.blocks[0])


def test_rejection_propagates_even_if_plan_lookup_breaks(tmp_path: Path) -> None:
    def boom(_session: str) -> None:
        raise RuntimeError("no plan")

    notifier, post, _, log = _make(tmp_path, plan_lookup=boom)
    _append(log, _line())
    notifier.tick()
    assert len(post.calls) == 1
    assert "배경" not in _all(post.blocks[0]) and "목표" not in _all(post.blocks[0])


def test_recurrence_within_ten_minutes_is_appended_to_existing_thread(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path)
    _append(log, _line())
    notifier.tick()
    clock.t += 599
    _append(log, _line())
    notifier.tick()
    assert [c[0] for c in post.calls] == ["", "1.0"]
    assert "누적 2회" in post.calls[1][1]
    assert "재발 2회" in _all(post.blocks[1])


def test_opens_new_message_after_ten_minutes(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path)
    _append(log, _line())
    notifier.tick()
    clock.t += 601
    _append(log, _line())
    notifier.tick()
    assert [c[0] for c in post.calls] == ["", ""]


def test_other_guards_are_grouped_separately(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line(guard="a"), _line(guard="b"))
    notifier.tick()
    assert [c[0] for c in post.calls] == ["", ""]


def test_context_not_reported(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line("context"), _line("rewrite"))
    notifier.tick()
    assert post.calls == []


def test_error_is_reported(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line("error", reason="KeyError: x"))
    notifier.tick()
    assert len(post.calls) == 1
    assert "KeyError" in _all(post.blocks[0])
    assert post.calls[0][1].startswith("가드 오류(통과됨) : ")
    assert post.blocks[0][0]["text"]["text"].startswith("⚠️ 가드 오류(통과됨)")


def test_first_startup_does_not_post_past_records(tmp_path: Path) -> None:
    notifier, post, _, _ = _make(tmp_path)
    notifier.tick()
    assert post.calls == []


def test_truncated_file_rewinds_offset_so_next_item_is_not_missed(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    log.write_text(_line(guard="n"), encoding="utf-8")
    assert log.stat().st_size < json.loads((tmp_path / "guard_deny_notify.json").read_text())["offset"]
    notifier.tick()
    assert len(post.calls) == 1


def test_does_not_send_when_the_off_switch_is_0(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path, env={OFF_ENV: "0"})
    _append(log, _line())
    notifier.tick()
    assert post.calls == []
    assert not (tmp_path / "guard_deny_notify.json").exists()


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


def test_a_cut_reason_does_not_end_inside_an_inline_code_span(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    # The span opens just under the cap and closes past it, so a plain slice
    # leaves the opening backtick unmatched and Slack renders the rest as code.
    reason = "낱" * (REASON_CHARS - 5) + "`readlink` 호출"
    _append(log, _line(reason=reason))
    notifier.tick()
    body = _reason_of(post.blocks[0])
    assert body.count("`") % 2 == 0, body[-60:]


def test_a_cut_reason_ends_at_a_word_boundary_and_says_it_was_cut(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line(reason="가 " * 400))
    notifier.tick()
    body = _reason_of(post.blocks[0])
    assert body.endswith("…(생략)")
    assert "가 가" in body


def test_a_reason_short_enough_is_left_alone(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line(reason="venv 는 설치된 라이브러리 폴더다"))
    notifier.tick()
    body = _reason_of(post.blocks[0])
    assert body.replace("*", "") == "venv 는 설치된 라이브러리 폴더다"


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


# --- Block Kit assembly ---------------------------------------------------


def test_new_message_blocks_have_header_fields_reason_in_order(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line(reason="첫 문장이다. 둘째 문장이다.", input_summary="command=ls"))
    notifier.tick()
    blocks = post.blocks[0]
    assert [b["type"] for b in blocks] == ["header", "section", "rich_text", "section"]
    assert blocks[0]["text"] == {"type": "plain_text", "text": "🚫 가드 거부 · g1", "emoji": True}
    fields = [f["text"] for f in blocks[1]["fields"]]
    assert fields == [
        "*도구*\nBash", "*시각*\n2026-12-08T10:00:00+0900", "*세션*\n`s1`",
    ]
    pre = blocks[2]["elements"][0]
    assert pre["type"] == "rich_text_preformatted"
    assert pre["elements"] == [{"type": "text", "text": "command=ls"}]
    assert blocks[3]["text"] == {"type": "mrkdwn", "text": "*사유*\n*첫 문장이다.* 둘째 문장이다."}


def test_text_fallback_is_one_line(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line(reason="a\nb", input_summary="x"))
    notifier.tick()
    assert post.calls[0][1] == "가드 거부 : g1 · Bash"


def test_recurrence_is_a_context_line_plus_input_and_omits_a_repeated_reason(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path)
    _append(log, _line(reason="같은 사유", input_summary="command=a"))
    notifier.tick()
    clock.t += 10
    _append(log, _line(reason="같은 사유", input_summary="command=b"))
    notifier.tick()
    again = post.blocks[1]
    assert [b["type"] for b in again] == ["context", "rich_text"]
    assert _texts(again)[0] == "🔁 재발 2회 · Bash · 2026-12-08T10:00:00+0900"
    assert _code_of(again) == ["command=b"]


def test_recurrence_with_a_different_reason_keeps_the_reason(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path)
    _append(log, _line(reason="사유 하나"))
    notifier.tick()
    clock.t += 10
    _append(log, _line(reason="사유 둘"))
    notifier.tick()
    assert _reason_of(post.blocks[1]).replace("*", "") == "사유 둘"


def test_blocks_redact_secrets_and_clip_every_field(tmp_path: Path) -> None:
    secret = "xoxb" + "-123456789012-abcdefghijklmnop"
    notifier, post, _, log = _make(tmp_path)
    _append(
        log,
        _line(reason=f"토큰 {secret} 노출. " + "가 " * 500, input_summary=f"curl -H {secret} " + "y" * 400),
    )
    notifier.tick()
    shown = _all(post.blocks[0])
    assert secret not in shown and secret not in post.calls[0][1]
    assert len(_code_of(post.blocks[0])[0]) <= 300
    assert len(_reason_of(post.blocks[0])) <= REASON_CHARS + 20


def test_reason_is_escaped_for_mrkdwn(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line(reason="<!channel> a&b 는 막힌다"))
    notifier.tick()
    body = _reason_of(post.blocks[0])
    assert "<!channel>" not in body and "&lt;!channel&gt;" in body and "a&amp;b" in body


def test_payload_fits_slack_block_kit_limits(tmp_path: Path) -> None:
    plan = {"intent": "의" * 900, "done_when": ["목" * 900]}
    notifier, post, _, log = _make(tmp_path, plan_lookup=lambda _s: plan)
    _append(
        log,
        _line(guard="가" * 400, reason="사" * 5000, input_summary="입" * 5000, session="세" * 3000),
    )
    notifier.tick()
    blocks = post.blocks[0]
    assert len(blocks) <= 50
    assert len(blocks[0]["text"]["text"]) <= 150
    for block in blocks:
        if block["type"] == "section":
            assert len(block.get("fields", [])) <= 10
            assert all(len(f["text"]) <= 2000 for f in block.get("fields", []))
            assert len(block.get("text", {}).get("text", "")) <= 3000
        if block["type"] == "context":
            assert len(block["elements"]) <= 10
            assert all(len(e["text"]) <= 3000 for e in block["elements"])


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
