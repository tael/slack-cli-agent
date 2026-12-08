"""GuardDenyNotifier: 가드 거부 jsonl 꼬리를 읽어 관리채널에 알린다."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from slack_cli_agent.core.application import Application
from slack_cli_agent.engine.transcript import BlockedToolCall
from slack_cli_agent.guard.hookkit import GUARD_LOG_FILE, GUARD_TAG
from slack_cli_agent.observability.blocked_selfheal import BlockedToolSelfHeal
from slack_cli_agent.observability.guard_deny_notify import OFF_ENV, GuardDenyNotifier


class FakePost:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, thread_ts: str, text: str) -> str | None:
        self.calls.append((thread_ts, text))
        return thread_ts or f"{len(self.calls)}.0"


def _line(decision: str = "deny", *, session: str = "s1", guard: str = "g1", reason: str = "막힘") -> str:
    return json.dumps({
        "time": "2026-12-08T10:00:00+0900", "session": session, "guard": guard,
        "tool": "Bash", "decision": decision, "reason": reason,
    }, ensure_ascii=False) + "\n"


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


def test_새_거부_한건이_올라간다(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line(reason="x" * 500))
    notifier.tick()
    assert len(post.calls) == 1
    thread, text = post.calls[0]
    assert thread == ""
    assert "g1" in text and "Bash" in text and "s1" in text
    assert "x" * 400 in text and "x" * 401 not in text


def test_계획이_있으면_배경과_목표가_붙는다(tmp_path: Path) -> None:
    plan = {"intent": "제안서를 PDF 로 만들어 올려 달라는 요청", "done_when": ["PDF 업로드"]}
    notifier, post, _, log = _make(tmp_path, plan_lookup=lambda session: plan if session == "s1" else None)
    _append(log, _line())
    notifier.tick()
    text = post.calls[0][1]
    assert "배경 : 제안서를 PDF 로 만들어 올려 달라는 요청" in text
    assert "목표 : PDF 업로드" in text


def test_done_when_이_없으면_출력항목을_목표로_쓴다(tmp_path: Path) -> None:
    plan = {"output": {"items": ["제안서 PDF 파일"]}, "ack": "올릴게요"}
    notifier, post, _, log = _make(tmp_path, plan_lookup=lambda _session: plan)
    _append(log, _line())
    notifier.tick()
    assert "목표 : 제안서 PDF 파일" in post.calls[0][1]
    assert "배경" not in post.calls[0][1]


def test_계획_조회가_깨져도_거부는_올라간다(tmp_path: Path) -> None:
    def boom(_session: str) -> None:
        raise RuntimeError("no plan")

    notifier, post, _, log = _make(tmp_path, plan_lookup=boom)
    _append(log, _line())
    notifier.tick()
    assert len(post.calls) == 1
    assert "배경" not in post.calls[0][1] and "목표" not in post.calls[0][1]


def test_십분_안_재발은_기존_스레드에_덧붙는다(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path)
    _append(log, _line())
    notifier.tick()
    clock.t += 599
    _append(log, _line())
    notifier.tick()
    assert [c[0] for c in post.calls] == ["", "1.0"]
    assert "누적 2회" in post.calls[1][1]


def test_십분이_지나면_새_메시지를_연다(tmp_path: Path) -> None:
    notifier, post, clock, log = _make(tmp_path)
    _append(log, _line())
    notifier.tick()
    clock.t += 601
    _append(log, _line())
    notifier.tick()
    assert [c[0] for c in post.calls] == ["", ""]


def test_다른_가드는_따로_묶인다(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line(guard="a"), _line(guard="b"))
    notifier.tick()
    assert [c[0] for c in post.calls] == ["", ""]


def test_context_는_알리지_않는다(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line("context"), _line("rewrite"))
    notifier.tick()
    assert post.calls == []


def test_error_는_알린다(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    _append(log, _line("error", reason="KeyError: x"))
    notifier.tick()
    assert len(post.calls) == 1
    assert "KeyError" in post.calls[0][1]


def test_첫_기동에_과거_레코드를_올리지_않는다(tmp_path: Path) -> None:
    notifier, post, _, _ = _make(tmp_path)
    notifier.tick()
    assert post.calls == []


def test_파일이_절단되면_offset_을_되돌려_다음_건을_놓치지_않는다(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path)
    log.write_text(_line(guard="n"), encoding="utf-8")
    assert log.stat().st_size < json.loads((tmp_path / "guard_deny_notify.json").read_text())["offset"]
    notifier.tick()
    assert len(post.calls) == 1


def test_끄는_스위치가_0_이면_전송하지_않는다(tmp_path: Path) -> None:
    notifier, post, _, log = _make(tmp_path, env={OFF_ENV: "0"})
    _append(log, _line())
    notifier.tick()
    assert post.calls == []
    assert not (tmp_path / "guard_deny_notify.json").exists()


def test_어드민_전송_실패시_소유자_DM_으로_넘어간다() -> None:
    dm: list[str] = []

    class FailingPublisher:
        def post(self, *args: object, **kwargs: object) -> str | None:
            raise RuntimeError("slack down")

    fake = SimpleNamespace(
        _profile=SimpleNamespace(troubleshoot_channel="C-ADMIN"),
        publisher=lambda: FailingPublisher(),
        _post_owner_dm=dm.append,
    )
    assert Application._post_admin_threaded(fake, "", "본문") is None  # type: ignore[arg-type]
    assert dm == ["본문"]


def test_어드민_채널이_비면_소유자_DM_으로_간다() -> None:
    dm: list[str] = []
    fake = SimpleNamespace(
        _profile=SimpleNamespace(troubleshoot_channel=""),
        publisher=lambda: None,
        _post_owner_dm=dm.append,
    )
    Application._post_admin_threaded(fake, "", "본문")  # type: ignore[arg-type]
    assert dm == ["본문"]


def test_blocked_selfheal_은_가드_꼬리표_건을_제외한다(tmp_path: Path) -> None:
    posts: list[str] = []
    heals: list[str] = []
    svc = BlockedToolSelfHeal(
        troubleshoot_channel="C-T",
        post=lambda ch, th, text, rich: posts.append(text) or "1.0",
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
