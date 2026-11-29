from __future__ import annotations

import io
import json
import os
from pathlib import Path
from typing import Any

import pytest
from test_application import write_profile

from slack_cli_agent.cli import SlackCliAgent
from slack_cli_agent.core.application import Application
from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.sim.runner import (
    SIM_BOT_ID,
    SimRequest,
    SimRunner,
    refresh_sim_state,
    sim_profile,
)
from slack_cli_agent.sim.workspace import SimEvent, SimWorkspace, visible_text


def workspace(tmp_path: Path, events: list[SimEvent] | None = None) -> SimWorkspace:
    return SimWorkspace(
        tmp_path / "ws.json", bot_name="시험봇", bot_user_id="U_BOT", bot_id="B_BOT",
        users={"U_OWNER": "소유자"}, channels={"C1": "테스트"},
        observer=events.append if events is not None else None,
    )


class TestSimWorkspace:
    def test_스레드_조회는_질문과_봇_답을_시간순으로_준다(self, tmp_path: Path) -> None:
        ws = workspace(tmp_path)
        question = ws.post_user_message("C1", "U_OWNER", "안녕")
        ws.chat_postMessage(channel="C1", text="답", thread_ts=question["ts"])
        messages = ws.conversations_replies(channel="C1", ts=question["ts"])["messages"]
        assert [m["text"] for m in messages] == ["안녕", "답"]
        assert messages[1]["bot_id"] == "B_BOT"

    def test_수정과_삭제가_스레드에_반영된다(self, tmp_path: Path) -> None:
        ws = workspace(tmp_path)
        question = ws.post_user_message("C1", "U_OWNER", "질문")
        first = ws.chat_postMessage(channel="C1", text="처음", thread_ts=question["ts"])["ts"]
        second = ws.chat_postMessage(channel="C1", text="지울 글", thread_ts=question["ts"])["ts"]
        ws.chat_update(channel="C1", ts=first, text="고친 답")
        ws.chat_delete(channel="C1", ts=second)
        assert [m["text"] for m in ws.thread("C1", question["ts"])] == ["질문", "고친 답"]

    def test_블록만_보낸_글도_본문을_읽을_수_있다(self, tmp_path: Path) -> None:
        ws = workspace(tmp_path)
        ts = ws.chat_postMessage(channel="C1", blocks=[{"type": "markdown", "text": "**굵게**"}])["ts"]
        assert ws.thread("C1", ts)[0]["text"] == "**굵게**"

    def test_블록이_있으면_화면_본문은_블록이고_text_는_슬랙처럼_그대로_둔다(self, tmp_path: Path) -> None:
        events: list[SimEvent] = []
        ws = workspace(tmp_path, events)
        blocks = [
            {"type": "markdown", "text": "첫 줄\n\n둘째 문단"},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": "꼬리"}]},
        ]
        ts = ws.chat_postMessage(channel="C1", text="첫 줄", blocks=blocks)["ts"]
        message = ws.thread("C1", ts)[0]
        assert message["text"] == "첫 줄"
        assert visible_text(message) == "첫 줄\n\n둘째 문단\n꼬리"
        assert events[0].text == "첫 줄\n\n둘째 문단\n꼬리"

    def test_진행_스트림은_이어붙고_관찰자에게_새_줄만_간다(self, tmp_path: Path) -> None:
        events: list[SimEvent] = []
        ws = workspace(tmp_path, events)
        ts = ws.chat_startStream(channel="C1", thread_ts="1.0", markdown_text="시작")["ts"]
        ws.chat_appendStream(channel="C1", ts=ts, markdown_text="\n둘째 줄")
        assert ws.thread("C1", "1.0")[0]["text"] == "시작\n둘째 줄"
        assert [e.text for e in events] == ["시작", "둘째 줄"]

    def test_같은_리액션을_두번_달면_슬랙처럼_거절한다(self, tmp_path: Path) -> None:
        ws = workspace(tmp_path)
        ts = ws.post_user_message("C1", "U_OWNER", "질문")["ts"]
        assert ws.reactions_add(channel="C1", timestamp=ts, name="eyes")["ok"] is True
        assert ws.reactions_add(channel="C1", timestamp=ts, name="eyes")["error"] == "already_reacted"

    def test_신원과_사용자_조회가_봇과_사람을_구분한다(self, tmp_path: Path) -> None:
        ws = workspace(tmp_path)
        assert ws.auth_test()["user_id"] == "U_BOT"
        assert ws.users_info(user="U_BOT")["user"]["is_bot"] is True
        assert ws.users_info(user="U_OWNER")["user"]["is_bot"] is False

    def test_api_call_은_같은_메서드로_보내고_data_로_읽힌다(self, tmp_path: Path) -> None:
        ws = workspace(tmp_path)
        ts = ws.post_user_message("C1", "U_OWNER", "질문")["ts"]
        data = ws.api_call("conversations.replies", params={"channel": "C1", "ts": ts}).data
        assert data["messages"][0]["text"] == "질문"

    def test_없는_메서드는_기록되고_ok_를_돌려준다(self, tmp_path: Path) -> None:
        ws = workspace(tmp_path)
        assert ws.pins_add(channel="C1")["ok"] is True
        ws.api_call("team.info")
        assert ws.unknown_calls == ["pins_add", "team.info"]

    def test_저장한_스레드를_다음_실행이_이어서_읽는다(self, tmp_path: Path) -> None:
        ws = workspace(tmp_path)
        ts = ws.post_user_message("C1", "U_OWNER", "질문")["ts"]
        ws.save()
        again = workspace(tmp_path)
        assert again.last_thread("C1") == ts
        assert again.thread("C1", ts)[0]["text"] == "질문"


class TestSimState:
    def _source(self, tmp_path: Path) -> Path:
        source = tmp_path / "bot"
        (source / "persona" / "knowledge").mkdir(parents=True)
        (source / "persona" / "knowledge" / "_common.md").write_text("지식", encoding="utf-8")
        (source / "memory").mkdir()
        (source / "memory" / "MEMORY.md").write_text("기억", encoding="utf-8")
        (source / "engine").mkdir()
        (source / "engine" / "settings-claude.json").write_text("{}", encoding="utf-8")
        (source / "engine" / "claude-home").mkdir()
        (source / "channels.json").write_text("{}", encoding="utf-8")
        (source / "state.db").write_text("운영 큐", encoding="utf-8")
        return source

    def test_읽는_파일은_복사하고_운영_큐는_가져오지_않는다(self, tmp_path: Path) -> None:
        source = self._source(tmp_path)
        target = tmp_path / "bot-sim"
        refresh_sim_state(source, target)
        assert (target / "persona" / "knowledge" / "_common.md").read_text(encoding="utf-8") == "지식"
        assert (target / "engine" / "settings-claude.json").exists()
        assert not (target / "engine" / "claude-home").exists()
        assert not (target / "state.db").exists()
        assert not (target / "memory").is_symlink()

    def test_시뮬레이션의_기억_쓰기는_운영_파일을_바꾸지_않는다(self, tmp_path: Path) -> None:
        source = self._source(tmp_path)
        target = tmp_path / "bot-sim"
        refresh_sim_state(source, target)
        before = os.stat(source / "memory" / "MEMORY.md").st_mtime_ns
        (target / "memory" / "MEMORY.md").write_text("시뮬레이션이 고침", encoding="utf-8")
        assert (source / "memory" / "MEMORY.md").read_text(encoding="utf-8") == "기억"
        assert os.stat(source / "memory" / "MEMORY.md").st_mtime_ns == before

    def test_다시_맞추면_운영에서_지운_파일이_사라진다(self, tmp_path: Path) -> None:
        source = self._source(tmp_path)
        target = tmp_path / "bot-sim"
        refresh_sim_state(source, target)
        (source / "persona" / "knowledge" / "_common.md").unlink()
        refresh_sim_state(source, target)
        assert not (target / "persona" / "knowledge" / "_common.md").exists()

    def test_운영_디렉터리를_대상으로_주면_거절한다(self, tmp_path: Path) -> None:
        source = self._source(tmp_path)
        with pytest.raises(ValueError):
            refresh_sim_state(source, source)

    def test_프로필은_상태_경로만_옮기고_작업_폴더는_둔다(self, tmp_path: Path) -> None:
        profile = write_profile(tmp_path, work_root=str(tmp_path / "work"))
        moved = sim_profile(profile, tmp_path / "sim")
        assert moved.paths.database == tmp_path / "sim" / "state.db"
        assert moved.data_dir == tmp_path / "sim" / "data"
        assert moved.work_root == tmp_path / "work"


class AnsweringInvoker:
    def __init__(self, body: str) -> None:
        self.body = body
        self.requests: list[Any] = []

    def invoke(self, request: Any, origin: Any = None) -> EngineResponse:
        self.requests.append(request)
        return EngineResponse(
            ok=True, body=self.body, session_id=request.session_id, model_actual="model-a",
            elapsed=0.1, turns=1, usage=None,
        )


class TestSimRunner:
    def _runner(self, tmp_path: Path, invoker: AnsweringInvoker, out: io.StringIO) -> SimRunner:
        profile = write_profile(tmp_path)
        profile.paths.ensure()
        profile.paths.channels.write_text(
            json.dumps({"C_TEST": {"name": "테스트", "mode": "default"}}, ensure_ascii=False), encoding="utf-8",
        )

        def factory(sim: Any, client: Any) -> Application:
            app = Application(sim, client)
            assert app.engine is not None
            app._invoker = invoker  # type: ignore[assignment]
            return app

        return SimRunner(profile, out=out, application_factory=factory, wait_timeout_sec=60)

    def test_질문이_운영_경로를_거쳐_스레드에_답으로_올라온다(self, tmp_path: Path) -> None:
        invoker = AnsweringInvoker("시뮬레이션 답")
        out = io.StringIO()
        result = self._runner(tmp_path, invoker, out).run(SimRequest(text="안녕"))
        assert invoker.requests, out.getvalue()
        assert "안녕" in invoker.requests[0].prompt
        assert any("시뮬레이션 답" in r["text"] for r in result.replies), out.getvalue()
        assert all(r["bot_id"] == SIM_BOT_ID for r in result.replies)
        assert result.timed_out is False

    def test_이어_묻기는_같은_스레드에_붙는다(self, tmp_path: Path) -> None:
        invoker = AnsweringInvoker("답")
        runner = self._runner(tmp_path, invoker, io.StringIO())
        first = runner.run(SimRequest(text="첫 질문"))
        second = runner.run(SimRequest(text="둘째 질문", continue_last=True, mention=False))
        assert second.thread_ts == first.thread_ts
        asked = [r for r in invoker.requests if "둘째 질문" in r.prompt]
        assert asked and f"thread_ts={first.thread_ts}" in asked[0].prompt

    def test_운영_상태_디렉터리의_큐를_건드리지_않는다(self, tmp_path: Path) -> None:
        invoker = AnsweringInvoker("답")
        runner = self._runner(tmp_path, invoker, io.StringIO())
        runner.run(SimRequest(text="질문"))
        assert not (tmp_path / "state" / "state.db").exists()
        assert (runner.sim_dir / "state.db").exists()


def test_sim_명령이_등록되어_있다() -> None:
    assert "sim" in SlackCliAgent().command_names()
