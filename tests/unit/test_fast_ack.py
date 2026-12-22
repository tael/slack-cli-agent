"""The ingress-side first reply: a fresh haiku call, its prompt and output rules, and the claim."""

from __future__ import annotations

import json
import os
import signal
import sys
import textwrap
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.core.ack_claims import WORKER_OWNER, AckClaims
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.fast_ack import (
    CliHaikuProcess,
    FastAck,
    HaikuResult,
    build_prompt,
    haiku_command,
    judge_ack,
    parse_ack,
    prior_messages,
    strip_mentions,
)
from slack_cli_agent.core.fast_ack_wiring import skip_short_requests
from slack_cli_agent.core.pipeline_ack import AckTarget
from slack_cli_agent.core.spawn import InlineTaskSpawner
from slack_cli_agent.core.timezones import KST

TS = "1700000001.000100"
NOW = 1700000003.0


def _ctx(**over: Any) -> RequestContext:
    base: dict[str, Any] = {"channel": "C1", "user": "U1", "ts": TS, "thread_ts": TS, "text": "내일 일정 알려줘"}
    base.update(over)
    return RequestContext(**base)


class FakeProcess:
    def __init__(self, result: HaikuResult) -> None:
        self._result = result
        self.prompt = ""
        self.closed = False

    def send(self, prompt: str) -> None:
        self.prompt = prompt

    def result(self) -> HaikuResult:
        return self._result

    def close(self) -> None:
        self.closed = True


class Rig:
    def __init__(self, tmp_path: Path, result: HaikuResult, *, target: bool = True, client: Any = None,
                 post: Callable[[str], object] | None = None, max_concurrent: int = 4) -> None:
        self.process = FakeProcess(result)
        self.posts: list[str] = []
        self.audits: list[dict[str, Any]] = []
        self.launched: list[tuple[list[str], Mapping[str, str], Path, float]] = []
        self.claims = AckClaims(tmp_path / "claims")

        def default_post(text: str) -> str:
            self.posts.append(text)
            return "300.1"

        def launch(cmd: list[str], env: Mapping[str, str], cwd: Path, timeout: float) -> FakeProcess:
            self.launched.append((cmd, env, cwd, timeout))
            return self.process

        self.service = FastAck(
            timeout_sec=6.0, claims=self.claims,
            ack_target=lambda _ctx: AckTarget(post=post or default_post) if target else None,
            client=client or _Client(), audit=lambda kind, **f: self.audits.append({"kind": kind, **f}),
            spawn=InlineTaskSpawner(), environment=lambda: {"PATH": "/bin"}, workdir=tmp_path / "work",
            launch=launch, clock=lambda: NOW, max_concurrent=max_concurrent,
        )

    def run(self, ctx: RequestContext | None = None) -> None:
        self.service.start(ctx or _ctx())

    @property
    def result(self) -> str | None:
        return self.audits[-1]["result"] if self.audits else None


class _Client:
    def __init__(self, replies: list[dict[str, Any]] | None = None, history: list[dict[str, Any]] | None = None,
                 delay: float = 0.0) -> None:
        self.replies, self.history, self.delay = replies or [], history or [], delay
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("replies", kwargs))
        time.sleep(self.delay)
        return {"messages": self.replies}

    def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("history", kwargs))
        return {"messages": self.history}


class TestCommand:
    def test_no_tools_mcp_setting_sources_hooks_or_session_file(self) -> None:
        cmd = haiku_command("claude")
        assert cmd[:2] == ["claude", "-p"] and cmd[cmd.index("--model") + 1] == "haiku"
        assert cmd[cmd.index("--tools") + 1] == ""
        assert "--strict-mcp-config" in cmd and cmd[cmd.index("--mcp-config") + 1] == '{"mcpServers":{}}'
        assert cmd[cmd.index("--setting-sources") + 1] == ""
        assert json.loads(cmd[cmd.index("--settings") + 1]) == {"disableAllHooks": True}
        assert "--disable-slash-commands" in cmd and "--no-session-persistence" in cmd
        assert cmd[cmd.index("--output-format") + 1] == "stream-json" and "--verbose" in cmd

    def test_the_system_prompt_forbids_following_the_request_and_names_skip(self) -> None:
        system = haiku_command("claude")[haiku_command("claude").index("--system-prompt") + 1]
        assert "SKIP" in system and "<요청>" in system and "80자" in system


class TestPrompt:
    def test_it_has_the_date_prior_messages_and_the_request_tail(self) -> None:
        now = datetime(2026, 12, 17, 9, 0, tzinfo=KST)
        prompt = build_prompt("가" * 2000 + "끝", [("사용자", "앞 질문"), ("봇", "앞 답")], now)
        assert "2026-12-17 (목요일)" in prompt
        assert "사용자: 앞 질문" in prompt and "봇: 앞 답" in prompt
        body = prompt.split("<요청>\n")[1].split("\n</요청>")[0]
        assert len(body) == 1500 and body.endswith("끝")

    def test_without_prior_messages_there_is_no_block(self) -> None:
        assert "<앞 대화>" not in build_prompt("질문", [], datetime(2026, 12, 17, tzinfo=KST))

    def test_a_posted_request_prompt_never_holds_other_threads(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, HaikuResult("ok", "확인할게요"), client=_Client(replies=[
            {"ts": "1700000000.000100", "text": "같은 스레드 글", "user": "U1"},
        ]))
        rig.run(_ctx(thread_ts="1700000000.000100"))
        assert "같은 스레드 글" in rig.process.prompt
        assert [c[1]["ts"] for c in rig.service._client.calls] == ["1700000000.000100"]


class TestParseAck:
    @pytest.mark.parametrize("raw", ["SKIP", "skip\n", " `SKIP` ", "\n\nSkip."])
    def test_skip_in_any_case_is_a_skip(self, raw: str) -> None:
        assert parse_ack(raw) == ("skip", "")

    def test_only_the_first_line_is_used(self) -> None:
        assert parse_ack("일정을 확인해볼게요\n그리고 답은 이렇습니다") == ("ok", "일정을 확인해볼게요")

    def test_mentions_are_removed(self) -> None:
        kind, text = parse_ack("<@U123ABC> <!channel> <!here> 일정을 확인해볼게요")
        assert kind == "ok" and "<" not in text and text == "일정을 확인해볼게요"

    def test_a_line_of_only_mentions_is_an_error(self) -> None:
        assert parse_ack("<@U123ABC>") == ("error", "")

    def test_the_capability_denial_filter_still_applies(self) -> None:
        kind, text = parse_ack("그건 할 수 없어요")
        assert kind == "ok" and "수 없" not in text

    def test_strip_mentions_keeps_ordinary_angle_text(self) -> None:
        assert strip_mentions("a <https://x.y> b") == "a <https://x.y> b"


class TestRun:
    def test_a_good_answer_is_claimed_posted_and_recorded(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, HaikuResult("ok", "내일 일정을 확인해볼게요"))
        rig.run()
        assert rig.posts == ["내일 일정을 확인해볼게요"] and rig.result == "posted"
        record = rig.claims.for_request("C1", TS).read()
        assert record["state"] == "posted" and record["source"] == "haiku" and record["message_ts"] == ["300.1"]
        assert rig.process.closed

    def test_the_audit_row_carries_the_timings(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, HaikuResult("ok", "확인할게요"))
        rig.run()
        row = rig.audits[0]
        assert row["kind"] == "fast_ack" and row["channel"] == "C1"
        assert row["launch_after_sec"] == round(NOW - float(TS), 3)
        assert {"model_sec", "post_sec", "user_latency_sec"} <= set(row)

    @pytest.mark.parametrize(("answer", "expected"), [
        (HaikuResult("error"), "error"),
        (HaikuResult("timeout"), "timeout"),
        (HaikuResult("ok", "SKIP"), "skip"),
        (HaikuResult("ok", "<@U1>"), "error"),
    ])
    def test_a_non_postable_answer_posts_nothing_and_leaves_no_claim(
        self, tmp_path: Path, answer: HaikuResult, expected: str,
    ) -> None:
        rig = Rig(tmp_path, answer)
        rig.run()
        assert rig.posts == [] and rig.result == expected
        assert rig.claims.for_request("C1", TS).read() == {}
        assert rig.process.closed

    @pytest.mark.parametrize(("answer", "reason"), [
        (HaikuResult("ok", "SKIP"), "token"),
        (HaikuResult("ok", "조회·작성·발송할 일이 없는 인사"), "echo"),
    ])
    def test_a_skip_records_whether_the_token_or_the_echo_check_caused_it(
        self, tmp_path: Path, answer: HaikuResult, reason: str,
    ) -> None:
        rig = Rig(tmp_path, answer)
        rig.run()
        assert rig.audits[-1]["result"] == "skip" and rig.audits[-1]["skip_reason"] == reason

    @pytest.mark.parametrize("answer", [HaikuResult("error"), HaikuResult("timeout"), HaikuResult("ok", "<@U1>")])
    def test_error_and_timeout_rows_have_no_skip_reason(self, tmp_path: Path, answer: HaikuResult) -> None:
        rig = Rig(tmp_path, answer)
        rig.run()
        assert "skip_reason" not in rig.audits[-1]

    def test_judge_ack_names_the_reason(self) -> None:
        assert judge_ack("SKIP") == ("skip", "", "token")
        assert judge_ack("조회·작성·발송할 일이 없는 인사")[::2] == ("skip", "echo")
        assert judge_ack("날씨를 확인할게요")[0] == "ok"

    def test_a_request_the_worker_would_not_ack_launches_nothing(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, HaikuResult("ok", "x"), target=False)
        rig.run()
        assert rig.launched == [] and rig.audits == []

    def test_a_short_request_launches_no_model_call_and_posts_nothing(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, HaikuResult("ok", "일정을 확인할게요."))
        rig.service._ack_target = skip_short_requests(20, rig.service._ack_target)
        rig.run(_ctx(text="<@U9> 일정 알려줘"))
        assert rig.launched == [] and rig.posts == []

    def test_a_long_request_still_gets_its_ack(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, HaikuResult("ok", "일정을 확인할게요."))
        rig.service._ack_target = skip_short_requests(20, rig.service._ack_target)
        rig.run(_ctx(text="다음 주 화요일부터 금요일까지 팀 일정을 정리해서 알려줘"))
        assert len(rig.launched) == 1
        assert rig.posts == ["일정을 확인할게요."]

    def test_zero_min_chars_acks_every_request(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, HaikuResult("ok", "일정을 확인할게요."))
        rig.service._ack_target = skip_short_requests(0, rig.service._ack_target)
        rig.run(_ctx(text="응"))
        assert len(rig.launched) == 1

    def test_the_call_gets_the_timeout_the_one_shot_env_and_an_empty_work_dir(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, HaikuResult("ok", "확인할게요"))
        rig.run()
        _cmd, env, cwd, timeout = rig.launched[0]
        assert timeout == 6.0 and cwd == tmp_path / "work" and cwd.is_dir() and not any(cwd.iterdir())
        assert env["DISABLE_PROMPT_CACHING"] == "1" and env["PATH"] == "/bin"

    def test_losing_the_claim_posts_nothing(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, HaikuResult("ok", "확인할게요"))
        assert rig.claims.for_request("C1", TS).claim(WORKER_OWNER)
        rig.run()
        assert rig.posts == [] and rig.result == "lost_claim"

    def test_a_failed_post_is_recorded_for_the_worker(self, tmp_path: Path) -> None:
        def boom(_text: str) -> None:
            raise RuntimeError("slack down")

        rig = Rig(tmp_path, HaikuResult("ok", "확인할게요"), post=boom)
        rig.run()
        assert rig.result == "error"
        assert rig.claims.for_request("C1", TS).read()["state"] == "failed"

    def test_an_empty_receipt_counts_as_not_posted(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, HaikuResult("ok", "확인할게요"), post=lambda _t: None)
        rig.run()
        assert rig.result == "error" and rig.claims.for_request("C1", TS).read()["state"] == "failed"

    def test_a_launch_failure_is_swallowed_into_an_error_row(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, HaikuResult("ok", "x"))

        def broken(*_a: Any) -> FakeProcess:
            raise FileNotFoundError("claude")

        rig.service._launch = broken
        rig.run()
        assert rig.result == "error" and rig.audits[0]["error"] == "FileNotFoundError"

    def test_over_the_concurrency_cap_nothing_launches(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, HaikuResult("ok", "x"), max_concurrent=1)
        assert rig.service._slots.acquire(blocking=False)
        rig.run()
        assert rig.result == "over_cap" and rig.launched == []

    def test_the_slot_is_released_after_a_run(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, HaikuResult("ok", "확인할게요"), max_concurrent=1)
        rig.run()
        rig.run(_ctx(ts="1700000009.000100", thread_ts="1700000009.000100"))
        assert [a["result"] for a in rig.audits] == ["posted", "posted"]


class TestPriorMessages:
    def test_a_thread_read_keeps_the_last_four_before_the_request(self) -> None:
        messages = [{"ts": f"1700000000.00{i}000", "text": f"글{i}", "user": "U1"} for i in range(1, 8)]
        messages.append({"ts": TS, "text": "요청 자신", "user": "U1"})
        found = prior_messages(_Client(replies=messages), _ctx(thread_ts="1700000000.001000"))
        assert [body for _role, body in found] == ["글4", "글5", "글6", "글7"]

    def test_bot_messages_are_labelled_and_long_ones_cut(self) -> None:
        client = _Client(replies=[
            {"ts": "1700000000.000200", "text": "나" * 300, "bot_id": "B1"},
            {"ts": "1700000000.000300", "text": "<@U9> 가", "user": "U1"},
            {"ts": "1700000000.000400", "text": "", "user": "U1"},
        ])
        found = prior_messages(client, _ctx(thread_ts="1700000000.000100"))
        assert found == [("봇", "나" * 200), ("사용자", "가")]

    def test_a_dm_reads_its_latest_messages_oldest_first(self) -> None:
        client = _Client(history=[{"ts": "3.0", "text": "둘째"}, {"ts": "2.0", "text": "첫째"}])
        found = prior_messages(client, _ctx(channel="D1", ts="9.0", thread_ts="9.0"))
        assert found == [("사용자", "첫째"), ("사용자", "둘째")] and client.calls[0][0] == "history"

    def test_a_new_channel_message_has_nothing_before_it(self) -> None:
        client = _Client()
        assert prior_messages(client, _ctx()) == [] and client.calls == []

    def test_a_slow_read_is_dropped_after_the_cap(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from slack_cli_agent.core import fast_ack

        monkeypatch.setattr(fast_ack, "CONTEXT_FETCH_SEC", 0.1)
        client = _Client(replies=[{"ts": "1.0", "text": "늦은 글"}], delay=0.6)
        rig = Rig(tmp_path, HaikuResult("ok", "확인할게요"), client=client)
        began = time.monotonic()
        rig.run(_ctx(thread_ts="1700000000.000100"))
        assert time.monotonic() - began < 0.5
        assert "늦은 글" not in rig.process.prompt and rig.result == "posted"


FAKE_CLAUDE = textwrap.dedent("""
    import json, sys, time
    mode = sys.argv[1]
    sys.stdin.read()
    if mode == "hang":
        time.sleep(60)
    print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
    if mode == "ok":
        print(json.dumps({"type": "result", "is_error": False, "result": "확인할게요"}), flush=True)
        time.sleep(30)
    if mode == "error":
        print(json.dumps({"type": "result", "is_error": True, "result": "usage limit"}), flush=True)
    if mode == "empty":
        print(json.dumps({"type": "result", "is_error": False, "result": "  "}), flush=True)
""")


class TestCliProcess:
    def _start(self, tmp_path: Path, mode: str, timeout: float = 5.0) -> CliHaikuProcess:
        script = tmp_path / "fake.py"
        script.write_text(FAKE_CLAUDE, encoding="utf-8")
        return CliHaikuProcess([sys.executable, str(script), mode], os.environ, tmp_path, timeout)

    def test_it_returns_at_the_result_line_without_waiting_for_the_exit(self, tmp_path: Path) -> None:
        process = self._start(tmp_path, "ok")
        began = time.monotonic()
        process.send("질문")
        assert process.result() == HaikuResult("ok", "확인할게요")
        assert time.monotonic() - began < 5.0
        process.close()

    @pytest.mark.parametrize("mode", ["error", "empty"])
    def test_an_error_or_blank_result_is_an_error(self, tmp_path: Path, mode: str) -> None:
        process = self._start(tmp_path, mode)
        process.send("질문")
        assert process.result().kind == "error"
        process.close()

    def test_a_timeout_kills_the_whole_process_group(self, tmp_path: Path) -> None:
        process = self._start(tmp_path, "hang", timeout=0.3)
        pid = process._proc.pid
        process.send("질문")
        assert process.result().kind == "timeout"
        process.close()
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, signal.SIG_DFL)

    def test_the_child_is_in_its_own_session(self, tmp_path: Path) -> None:
        process = self._start(tmp_path, "ok")
        assert os.getpgid(process._proc.pid) == process._proc.pid != os.getpgid(0)
        process.close()
