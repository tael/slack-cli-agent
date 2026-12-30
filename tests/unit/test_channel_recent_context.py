"""Recent-roots block on a new session's first turn, and the slack_channel_history tool."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest
from identity_support import fake_identity
from pipeline_builders import build_pipeline, make_ctx, ok_response
from pipeline_fakes import ReadViaTranscript
from pipeline_support import swap
from slack_sdk.errors import SlackApiError

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.mcp.slack_readonly import TOOLS, handle_channel_history
from slack_cli_agent.observability.notices import NoticeCatalog
from slack_cli_agent.session.manager import SessionDecision
from slack_cli_agent.slack import channel_context
from slack_cli_agent.slack.channel_context import CUT_MARK, HEADER
from slack_cli_agent.slack.transcript import TranscriptBuilder

NOW = 1_700_000_000.0


class FakeSlack:
    def __init__(self, messages: list[dict[str, Any]] | None = None, error: Exception | None = None) -> None:
        self.messages = messages or []
        self.error = error
        self.history_calls: list[str] = []

    def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        self.history_calls.append(kwargs["channel"])
        if self.error:
            raise self.error
        return {"messages": self.messages}

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        return {"messages": []}


def post(ts: float, text: str, **extra: Any) -> dict[str, Any]:
    return {"ts": f"{ts:.6f}", "user": "U1", "text": text, **extra}


def builder(client: FakeSlack) -> TranscriptBuilder:
    b = TranscriptBuilder(
        client, RuntimeSettings(), NoticeCatalog(),
        name_resolver=lambda uid: {"U1": "김철수"}.get(uid, ""),
        identity=fake_identity(), bot_display_name="테스트봇",
    )
    b._recent._clock = lambda: NOW + 100
    return b


def block(client: FakeSlack, **kw: Any) -> str:
    return builder(client).recent_roots("C1", kw.pop("current_ts", "9999999999.000000"), **kw)


@pytest.fixture(autouse=True)
def _reset_counters() -> None:
    channel_context.COUNTERS.clear()


class TestBlock:
    def test_same_channel_recent_roots_are_in_block_oldest_first(self) -> None:
        out = block(FakeSlack([post(NOW + 20, "둘째 글", reply_count=3), post(NOW + 10, "첫째 글")]))
        assert out.startswith(HEADER)
        assert out.index("첫째 글") < out.index("둘째 글")
        assert "김철수" in out and f"ts={NOW + 20:.6f}" in out and "답글 3" in out

    def test_other_channel_posts_are_not_read(self) -> None:
        c = FakeSlack([post(NOW, "다른 채널 글")])
        builder(c).recent_roots("C1", "9999999999.000000")
        assert c.history_calls == ["C1"]

    def test_excludes_current_thread_parent_replies_and_notices(self) -> None:
        notice = next(iter(NoticeCatalog()._texts.values()))
        msgs = [
            post(NOW + 1, "부모 글"),
            post(NOW + 2, "현재 글"),
            post(NOW + 3, "스레드안댓글", thread_ts=f"{NOW + 1:.6f}"),
            post(NOW + 4, notice),
            post(NOW + 5, "남는 글"),
            post(NOW + 6, "브로드캐스트", thread_ts=f"{NOW + 1:.6f}", subtype="thread_broadcast"),
        ]
        out = block(FakeSlack(msgs), current_ts=f"{NOW + 2:.6f}", exclude_ts=frozenset({f"{NOW + 1:.6f}"}))
        assert "남는 글" in out and "브로드캐스트" in out
        for gone in ("부모 글", "현재 글", "스레드안댓글", notice):
            assert gone not in out.replace("브로드캐스트", "")

    def test_bot_own_post_is_included(self) -> None:
        out = block(FakeSlack([{"ts": f"{NOW:.6f}", "bot_id": "B_BOT", "text": "봇 글"}]))
        assert "봇 글" in out

    def test_budgets_owner_and_light(self) -> None:
        msgs = [post(NOW + i, "가" * 300) for i in range(30)]
        owner = block(FakeSlack(msgs))
        lines = owner.split("\n")[1:]
        assert len(lines) <= 10 and len("\n".join(lines)) <= 4000
        light = block(FakeSlack(msgs), light=True).split("\n")[1:]
        assert len(light) <= 5 and len("\n".join(light)) <= 2000

    def test_long_post_is_cut_at_400_with_mark(self) -> None:
        out = block(FakeSlack([post(NOW, "나" * 1000)]))
        assert "나" * 400 in out and "나" * 401 not in out and CUT_MARK in out

    def test_failure_gives_empty_block_and_counts(self) -> None:
        assert block(FakeSlack(error=RuntimeError("ratelimited"))) == ""
        assert channel_context.COUNTERS["failed"] == 1

    def test_slack_ratelimited_gives_empty_block_and_turn_continues(self) -> None:
        err = SlackApiError(message="failed", response={"ok": False, "error": "ratelimited"})
        b = builder(FakeSlack(error=err))
        assert b.recent_roots("C1", "9999999999.000000") == ""
        assert channel_context.COUNTERS["failed"] == 1
        assert b.recent_roots("C1", "9999999999.000000") == ""
        assert channel_context.COUNTERS["failed"] == 2

    def test_counters_and_cache(self) -> None:
        c = FakeSlack([post(NOW, "글")])
        b = builder(c)
        b.recent_roots("C1", "1.0")
        b.recent_roots("C1", "1.0")
        assert len(c.history_calls) == 1
        assert channel_context.COUNTERS["injected"] == 2
        assert channel_context.COUNTERS["cache_hit"] == 1
        builder(FakeSlack([])).recent_roots("C1", "1.0")
        assert channel_context.COUNTERS["empty"] == 1


class RecordingTranscript(ReadViaTranscript):
    def __init__(self, inner: Any, recent: str = "RECENT", fail: bool = False) -> None:
        self._inner, self._recent, self._fail = inner, recent, fail
        self.recent_calls: list[tuple[Any, ...]] = []

    def thread_transcript(self, *a: Any, **k: Any) -> str:
        self._inner.thread_transcript(*a, **k)
        return "HISTORY"

    def recent_roots(self, channel: str, current_ts: str, exclude_ts: frozenset[str], light: bool = False) -> str:
        self.recent_calls.append((channel, current_ts, exclude_ts, light))
        if self._fail:
            raise RuntimeError("실패")
        return self._recent

    def with_history(self, transcript: str, current: Any, recent: str = "") -> str:
        out = self._inner.with_history(transcript, current)
        return f"{recent}\n\n{out}" if recent else out


def _decision(resume: bool) -> SessionDecision:
    return SessionDecision(session_id="s", resume=resume, rebuild_full=False, after_ts=None)


def _pipeline(**kw: Any) -> tuple[Any, RecordingTranscript]:
    pipeline, parts = build_pipeline(responses=[ok_response()])
    rec = RecordingTranscript(parts["transcript"], **kw)
    swap(pipeline, transcript=rec)
    return pipeline, rec


class TestPipeline:
    def test_new_session_first_turn_gets_block_before_history(self) -> None:
        pipeline, rec = _pipeline()
        ctx = make_ctx(thread_ts="1700000000.000001")
        prompt = pipeline._prompt.build(ctx, "thread", _decision(False))
        assert prompt.index("RECENT") < prompt.index("HISTORY")
        assert rec.recent_calls[0][2] == frozenset({"1700000000.000001"})

    def test_resumed_turn_gets_no_block(self) -> None:
        pipeline, rec = _pipeline()
        pipeline._prompt.build(make_ctx(), "thread", _decision(True))
        assert rec.recent_calls == []

    def test_channel_scope_gets_no_block_even_new_or_resumed(self) -> None:
        pipeline, rec = _pipeline()
        for resume in (False, True):
            pipeline._prompt.build(make_ctx(), "channel", _decision(resume))
        assert rec.recent_calls == []

    def test_block_failure_keeps_turn_going(self) -> None:
        pipeline, _ = _pipeline(fail=True)
        prompt = pipeline._prompt.build(make_ctx(), "thread", _decision(False))
        assert "HISTORY" in prompt and "RECENT" not in prompt


def call_with(responses: dict[str, dict[str, Any]], log: list[tuple[str, str]] | None = None) -> Any:
    def call(method: str, params: Any, token: str) -> dict[str, Any]:
        if log is not None:
            log.append((method, token))
        return responses[f"{method}:{token}"] if f"{method}:{token}" in responses else responses[method]
    return call


class TestHistoryTool:
    def test_description_names_purpose(self) -> None:
        tool = next(t for t in TOOLS if t["name"] == "slack_channel_history")
        assert "같은 채널의 앞선 맥락이 필요할 때" in tool["description"]

    def test_lines_without_reply_bodies_and_guide(self) -> None:
        msgs = [
            {"ts": "3.0", "user": "U1", "text": "x" * 900, "reply_count": 2},
            {"ts": "2.5", "user": "U1", "text": "답글", "thread_ts": "2.0"},
            {"ts": "2.0", "user": "U1", "text": "루트"},
        ]
        out = handle_channel_history(
            {"channel": "C1", "limit": 99},
            call=call_with({"conversations.history": {"ok": True, "messages": msgs}}),
            bot_token="b", user_token="",
        )
        assert out["count"] == 2 and "답글 2" in out["lines"][1] and "x" * 601 not in out["lines"][1]
        assert not any("답글 |" in line and "ts=2.5" in line for line in out["lines"])
        assert "slack_message_lookup" in out["guide"]
        assert "slack-read" in out["guide"] and ".py" not in out["guide"]

    def test_limit_100_is_capped_at_40_in_api_request(self) -> None:
        sent: list[Mapping[str, str]] = []

        def call(method: str, params: Mapping[str, str], token: str) -> dict[str, Any]:
            sent.append(params)
            return {"ok": True, "messages": []}

        handle_channel_history({"channel": "C1", "limit": 100}, call=call, bot_token="b", user_token="")
        assert sent and all(int(p["limit"]) <= 40 for p in sent)

    def test_700_char_body_is_cut_at_600_with_mark(self) -> None:
        out = handle_channel_history(
            {"channel": "C1"},
            call=call_with({"conversations.history": {"ok": True, "messages": [
                {"ts": "3.0", "user": "U1", "text": "y" * 700},
            ]}}),
            bot_token="b", user_token="",
        )
        line = out["lines"][0]
        assert "y" * 600 in line and "y" * 601 not in line and CUT_MARK in line

    def _refused(self, info: dict[str, Any], owner: bool = False) -> dict[str, Any]:
        log: list[tuple[str, str]] = []
        out = handle_channel_history(
            {"channel": "G1"},
            call=call_with({
                "conversations.history:b": {"ok": False, "error": "not_in_channel"},
                "conversations.history:u": {"ok": True, "messages": [post(1.0, "비밀")]},
                "conversations.info": {"ok": True, "channel": info},
            }, log),
            bot_token="b", user_token="u", owner_turn=owner,
        )
        assert ("conversations.history", "u") not in log or "error" not in out
        return out

    def test_dm_refused(self) -> None:
        assert "error" in self._refused({"is_im": True}, owner=True)

    def test_private_refused_on_non_owner_turn_but_open_for_owner(self) -> None:
        assert "error" in self._refused({"is_private": True})
        assert "error" not in self._refused({"is_private": True}, owner=True)
