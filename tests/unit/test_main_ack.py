"""The main model's own `ACK:` line becomes the intake ack (settings.main_ack)."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from test_engine import FakeCompleted, RecordingEngine, claude_profile, pass_policy, request
from test_intake_ack import Poster, _hold, _plan, _wait_for, _write

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.intake_ack import (
    AckFiles,
    IntakeAck,
    read_main_ack,
    strip_leading_ack,
)
from slack_cli_agent.engine.runner import EngineRunner
from slack_cli_agent.prompt.flow_sections import MainAckSection
from slack_cli_agent.prompt.sections import CompositionContext

ACK_TEXT = "서울 기준으로 오늘 날씨를 찾아볼게요"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def _line(kind: str, *, at: float, text: str = "", stop: str = "tool_use") -> str:
    if kind == "text":
        block: dict[str, Any] = {"type": "text", "text": text}
    elif kind == "thinking":
        block = {"type": "thinking", "thinking": ""}
    else:
        block = {"type": "tool_use", "name": "Bash", "input": {}}
    row = {
        "type": "assistant", "timestamp": _iso(at),
        "message": {"id": "m1", "content": [block], "stop_reason": stop},
    }
    return json.dumps(row, ensure_ascii=False) + "\n"


def _append(path: Path, *lines: str) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.writelines(lines)


class TestReadMainAck:
    def test_ack_line_before_a_tool_call_is_read(self, tmp_path: Path) -> None:
        now = time.time()
        t = tmp_path / "s.jsonl"
        _append(t, _line("thinking", at=now), _line("text", at=now, text=f"ACK: {ACK_TEXT}"),
                _line("tool", at=now))
        assert read_main_ack(t, 0, now) == (ACK_TEXT, True)

    def test_nothing_new_is_undecided(self, tmp_path: Path) -> None:
        now = time.time()
        t = tmp_path / "s.jsonl"
        _append(t, _line("text", at=now, text=f"ACK: {ACK_TEXT}"))
        assert read_main_ack(t, t.stat().st_size, now) == (None, False)
        assert read_main_ack(tmp_path / "missing.jsonl", 0, now) == (None, False)

    def test_an_earlier_turn_by_timestamp_is_skipped(self, tmp_path: Path) -> None:
        now = time.time()
        t = tmp_path / "s.jsonl"
        _append(t, _line("text", at=now - 60, text=f"ACK: {ACK_TEXT}"))
        assert read_main_ack(t, 0, now) == (None, False)

    @pytest.mark.parametrize("text,stop", [
        ("바로 답합니다", "tool_use"),
        (f"ACK: {ACK_TEXT}\n본문까지 같이 썼다", "tool_use"),
        (f"ACK: {ACK_TEXT}", "end_turn"),
    ])
    def test_a_first_text_that_is_not_a_lone_ack_before_a_tool_decides_no(
        self, tmp_path: Path, text: str, stop: str,
    ) -> None:
        now = time.time()
        t = tmp_path / "s.jsonl"
        _append(t, _line("text", at=now, text=text, stop=stop))
        assert read_main_ack(t, 0, now) == (None, True)

    def test_a_tool_call_without_text_decides_no(self, tmp_path: Path) -> None:
        now = time.time()
        t = tmp_path / "s.jsonl"
        _append(t, _line("tool", at=now), _line("text", at=now, text=f"ACK: {ACK_TEXT}"))
        assert read_main_ack(t, 0, now) == (None, True)

    def test_a_partly_written_line_is_undecided(self, tmp_path: Path) -> None:
        now = time.time()
        t = tmp_path / "s.jsonl"
        _append(t, _line("text", at=now, text=f"ACK: {ACK_TEXT}")[:30])
        assert read_main_ack(t, 0, now) == (None, False)


class TestStripLeadingAck:
    @pytest.mark.parametrize("body,expected", [
        (f"ACK: {ACK_TEXT}\n본문", "본문"),
        (f"ACK: {ACK_TEXT}\n\n본문", "본문"),
        (f"ACK: {ACK_TEXT}", ACK_TEXT),
        ("본문\nACK: 중간", "본문\nACK: 중간"),
        ("본문", "본문"),
        ("", ""),
    ])
    def test_only_the_first_line_goes(self, body: str, expected: str) -> None:
        assert strip_leading_ack(body) == expected


def _watcher(plan_file: Path, transcript: Path, poster: Poster, **kw: Any) -> IntakeAck:
    return IntakeAck(
        resolve_plan=lambda: plan_file, files=AckFiles(transcript=lambda: transcript), post=poster,
        after_sec=0, start=time.time(), poll_sec=0.01, **kw,
    )


class TestIntakeAckMainSource:
    def test_main_ack_posts_before_the_plan_exists(self, tmp_path: Path) -> None:
        plan_file, transcript, poster = tmp_path / "s.plan.json", tmp_path / "s.jsonl", Poster()
        with _watcher(plan_file, transcript, poster) as ack:
            _append(transcript, _line("text", at=time.time(), text=f"ACK: {ACK_TEXT}"))
            _wait_for(lambda: poster.texts)
        assert poster.texts == [ACK_TEXT]
        assert ack.outcome.posted and ack.outcome.audit_fields()["ack_source"] == "main"

    def test_lines_already_in_the_file_at_start_are_not_posted(self, tmp_path: Path) -> None:
        plan_file, transcript, poster = tmp_path / "s.plan.json", tmp_path / "s.jsonl", Poster()
        _append(transcript, _line("text", at=time.time() + 5, text=f"ACK: {ACK_TEXT}"))
        with _watcher(plan_file, transcript, poster):
            _hold(0.1)
        assert poster.texts == []

    def test_plan_ack_still_posts_when_the_main_wrote_none(self, tmp_path: Path) -> None:
        plan_file, transcript, poster = tmp_path / "s.plan.json", tmp_path / "s.jsonl", Poster()
        with _watcher(plan_file, transcript, poster) as ack:
            _append(transcript, _line("tool", at=time.time()))
            _hold(0.05)
            _write(plan_file, _plan())
            _wait_for(lambda: poster.texts)
        assert poster.texts == [_plan()["ack"]]
        assert ack.outcome.audit_fields()["ack_source"] == "plan"

    def test_main_ack_goes_through_the_same_filters(self, tmp_path: Path) -> None:
        plan_file, transcript, poster = tmp_path / "s.plan.json", tmp_path / "s.jsonl", Poster()
        with _watcher(plan_file, transcript, poster):
            _append(transcript, _line(
                "text", at=time.time(), text=f"ACK: 권한이 없어 할 수 없어요. {ACK_TEXT}",
            ))
            _wait_for(lambda: poster.texts)
        assert poster.texts == [ACK_TEXT]

    def test_a_new_session_path_is_read_from_its_start(self, tmp_path: Path) -> None:
        plan_file, poster = tmp_path / "s.plan.json", Poster()
        first, second = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
        _append(first, _line("text", at=time.time() + 5, text="ACK: 이전 턴"))
        current = [first]
        ack = IntakeAck(
            resolve_plan=lambda: plan_file, files=AckFiles(transcript=lambda: current[0]), post=poster,
            after_sec=0, start=time.time(), poll_sec=0.01,
        )
        with ack:
            current[0] = second
            _append(second, _line("text", at=time.time(), text=f"ACK: {ACK_TEXT}"))
            _wait_for(lambda: poster.texts)
        assert poster.texts == [ACK_TEXT]


class TestRunnerStrip:
    class _Claude(RecordingEngine):
        name = "claude"

    @pytest.mark.parametrize("on,expected", [(True, "본문"), (False, f"ACK: {ACK_TEXT}\n본문")])
    def test_the_answer_loses_its_ack_line_only_when_on(
        self, tmp_path: Path, on: bool, expected: str,
    ) -> None:
        settings = RuntimeSettings(main_ack=on)
        engine = self._Claude(claude_profile(tmp_path), settings)

        def fake(cmd: Any, cwd: Any, timeout: Any, env: Any = None) -> FakeCompleted:
            return FakeCompleted(stdout=f"ACK: {ACK_TEXT}\n본문", returncode=0)

        runner = EngineRunner(settings, subprocess_runner=fake, environment_policy=pass_policy())
        assert runner.run(engine, request()).body == expected


class TestSection:
    def _ctx(self, **kw: Any) -> CompositionContext:
        from slack_cli_agent.auth.principal import Principal, TrustLevel
        owner = Principal(user_id="U1", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)
        return CompositionContext(principal=owner, **kw)

    def test_applies_only_when_enabled_and_the_turn_posts_a_main_ack(self) -> None:
        assert MainAckSection(enabled=True).applies_to(self._ctx(main_ack=True))
        assert not MainAckSection(enabled=True).applies_to(self._ctx(main_ack=False))
        assert not MainAckSection(enabled=False).applies_to(self._ctx(main_ack=True))


def test_setting_defaults_off() -> None:
    assert RuntimeSettings().main_ack is False


class TestPipelineWiring:
    def _pipeline(self, tmp_path: Path, *, main_ack: bool, engine: str = "claude") -> Any:
        from test_intake_ack import TestPipeline

        pipeline, deps, _, order = TestPipeline()._pipeline(tmp_path, on=True, plan=None)
        pipeline._main_ack = main_ack

        class _Engine(type(pipeline._engine)):  # type: ignore[misc]
            name = engine

        pipeline._engine = _Engine()
        return pipeline, deps, order

    def test_the_main_ack_is_posted_before_the_answer(self, tmp_path: Path) -> None:
        pipeline, deps, order = self._pipeline(tmp_path, main_ack=True)
        transcript = tmp_path / "s"
        runner = deps["runner"]
        inner = runner.run

        def writes_ack(engine: Any, req: Any) -> Any:
            _append(transcript, _line("text", at=time.time(), text=f"ACK: {ACK_TEXT}"))
            _wait_for(lambda: ACK_TEXT in order)
            return inner(engine, req)

        runner.run = writes_ack
        from test_pipeline import make_ctx

        pipeline.handle(make_ctx(user="UOWNER", text="다음 주 일정을 정리해줘"))
        texts = [p["text"] for p in deps["publisher"].posted]
        assert texts[0] == ACK_TEXT and len(texts) == 2
        assert deps["audit"].records[0]["ack_source"] == "main"
        assert pipeline._composer.contexts[-1].main_ack is True

    def test_off_gives_no_rule_and_keeps_the_plan_source(self, tmp_path: Path) -> None:
        from test_pipeline import make_ctx

        pipeline, _, _ = self._pipeline(tmp_path, main_ack=False)
        pipeline.handle(make_ctx(user="UOWNER", text="다음 주 일정을 정리해줘"))
        assert pipeline._composer.contexts[-1].main_ack is False

    @pytest.mark.parametrize("main_ack,engine,channel_on,expected", [
        (True, "claude", True, True),
        (False, "claude", True, False),
        (True, "codex", True, False),
        (True, "claude", False, False),
    ])
    def test_prompt_and_watcher_share_one_condition(
        self, tmp_path: Path, main_ack: bool, engine: str, channel_on: bool, expected: bool,
    ) -> None:
        from slack_cli_agent.auth.principal import TurnTier
        from slack_cli_agent.config.channel import ChannelConfig

        pipeline, _, _ = self._pipeline(tmp_path, main_ack=main_ack, engine=engine)
        config = ChannelConfig(channel_id="C1", intake_ack=channel_on)
        assert pipeline._main_ack_applies(TurnTier.OWNER, config, True) is expected
        assert pipeline._main_ack_applies(TurnTier.OWNER, config, False) is False
