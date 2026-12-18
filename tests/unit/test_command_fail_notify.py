from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from slack_cli_agent.core.application import Application
from slack_cli_agent.engine.transcript import ClaudeTranscriptReader, FailedToolCall
from slack_cli_agent.guard.hookkit import GUARD_TAG
from slack_cli_agent.observability.command_fail_notify import OFF_ENV, CommandFailNotifier


class FakePost:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, thread_ts: str, text: str) -> str | None:
        self.calls.append((thread_ts, text))
        return thread_ts or f"{len(self.calls)}.0"


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _fail(reason: str = "Exit code 1\nremote: tests failed", tool: str = "Bash") -> FailedToolCall:
    return FailedToolCall(tool=tool, tool_input={"command": "git push"}, reason=reason)


def _make(tmp_path: Path, env: dict[str, str] | None = None):
    post = FakePost()
    clock = Clock()
    notifier = CommandFailNotifier(state_dir=tmp_path, post=post, now=clock, env=env or {})
    return notifier, post, clock


def _handle(notifier: CommandFailNotifier, *calls: FailedToolCall) -> None:
    notifier.handle(calls, channel="C1", thread_ts="1.1", turn_id="sess@1")


def test_two_failures_for_same_reason_notify(tmp_path: Path) -> None:
    notifier, post, _ = _make(tmp_path)
    _handle(notifier, _fail(), _fail())
    assert len(post.calls) == 1
    thread, text = post.calls[0]
    assert thread == ""
    assert "Bash 2회" in text and "git push" in text and "C1" in text and "sess@1" in text


def test_one_failure_for_same_reason_does_not_notify(tmp_path: Path) -> None:
    notifier, post, _ = _make(tmp_path)
    _handle(notifier, _fail())
    assert post.calls == []


def test_does_not_notify_if_failures_with_different_reasons_occur_once_each(tmp_path: Path) -> None:
    notifier, post, _ = _make(tmp_path)
    _handle(notifier, _fail("Exit code 1\ntests failed"), _fail("Exit code 128\nbranch protection"))
    assert post.calls == []


def test_failures_differing_only_in_temporary_path_and_time_group_under_same_reason(tmp_path: Path) -> None:
    notifier, post, _ = _make(tmp_path)
    _handle(
        notifier,
        _fail("Exit code 1\nfail at /private/var/folders/ab/cd/T/tmpa1b2c3/x.py:12 2026-12-08T10:00:01+09:00"),
        _fail("Exit code 1\nfail at /tmp/tmpz9y8x7/x.py:48 2026-12-08T10:03:44+09:00"),
    )
    assert len(post.calls) == 1


def test_failure_with_a_guard_tag_is_excluded(tmp_path: Path) -> None:
    notifier, post, _ = _make(tmp_path)
    tagged = "막힘" + GUARD_TAG.format(name="g1")
    _handle(notifier, _fail(tagged), _fail(tagged))
    assert post.calls == []


def test_recurrence_within_10_minutes_appends_to_existing_thread(tmp_path: Path) -> None:
    notifier, post, clock = _make(tmp_path)
    _handle(notifier, _fail(), _fail())
    clock.t += 300
    _handle(notifier, _fail(), _fail())
    assert [c[0] for c in post.calls] == ["", "1.0"]
    assert "재발" in post.calls[1][1]
    clock.t += 700
    _handle(notifier, _fail(), _fail())
    assert post.calls[2][0] == ""


def test_does_not_send_when_the_off_switch_is_0(tmp_path: Path) -> None:
    notifier, post, _ = _make(tmp_path, env={OFF_ENV: "0"})
    _handle(notifier, _fail(), _fail())
    assert post.calls == []
    assert not (tmp_path / "command_fail_notify.json").exists()


def test_admin_send_failure_falls_over_to_owner_dm(tmp_path: Path) -> None:
    dm: list[str] = []

    class FailingPublisher:
        def post(self, *args: object, **kwargs: object) -> str | None:
            raise RuntimeError("slack down")

    fake = SimpleNamespace(
        _profile=SimpleNamespace(troubleshoot_channel="C-ADMIN", state_dir=tmp_path),
        publisher=lambda: FailingPublisher(),
        _post_owner_dm=lambda text, blocks=None: dm.append(text),
    )
    fake._post_admin_threaded = lambda t, x: Application._post_admin_threaded(fake, t, x)  # type: ignore[arg-type]
    notifier = CommandFailNotifier(state_dir=tmp_path, post=fake._post_admin_threaded, env={})
    _handle(notifier, _fail(), _fail())
    assert len(dm) == 1 and "Bash 2회" in dm[0]


def test_extracts_failure_shape_from_transcript(tmp_path: Path) -> None:
    def line(role: str, ts: str, block: dict[str, object]) -> str:
        return json.dumps({"type": role, "timestamp": ts, "message": {"content": [block]}})

    rows = [
        line("assistant", "2026-12-08T10:00:00+00:00",
             {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "git push"}}),
        line("user", "2026-12-08T10:00:01+00:00",
             {"type": "tool_result", "tool_use_id": "a", "is_error": True, "content": "Exit code 1\nboom"}),
        line("assistant", "2026-12-08T10:00:02+00:00",
             {"type": "tool_use", "id": "b", "name": "Bash", "input": {"command": "ls"}}),
        line("user", "2026-12-08T10:00:03+00:00",
             {"type": "tool_result", "tool_use_id": "b", "content": "ok"}),
        line("assistant", "2026-12-08T10:00:04+00:00",
             {"type": "tool_use", "id": "c", "name": "Bash", "input": {"command": "x"}}),
        line("user", "2026-12-08T10:00:05+00:00",
             {"type": "tool_result", "tool_use_id": "c", "is_error": True,
              "content": [{"type": "text", "text": "PreToolUse:Bash hook error: no"}]}),
    ]
    reader = ClaudeTranscriptReader(tmp_path / "w", home=tmp_path)
    path = reader.transcript_path("s1")
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    failed = reader.turn_failed_calls("s1", 0.0)
    assert failed is not None and len(failed) == 1
    assert failed[0].tool == "Bash" and failed[0].reason.startswith("Exit code 1")
