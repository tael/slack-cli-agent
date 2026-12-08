"""Parser tests for the session transcript reader in engine/transcript.py.

The jsonl format dependency must stay inside the reader; callers see only
TranscriptEvent lists.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slack_cli_agent.config.profile import EngineSpec
from slack_cli_agent.engine.transcript import (
    ClaudeTranscriptReader,
    CodexTranscriptReader,
    SessionTranscriptReader,
    TranscriptEvent,
    TranscriptReaderRegistry,
)


def _write_jsonl(path: Path, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines),
        encoding="utf-8",
    )


class TestClaudeTranscriptReader경로:
    def test_workdir_슬러그로_경로를_만든다(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/Users/x/proj.name"), home=tmp_path)
        path = reader.transcript_path("세션1")
        assert path == tmp_path / ".claude" / "projects" / "-Users-x-proj-name" / "세션1.jsonl"

    def test_파일이_없으면_빈_목록이다(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
        assert reader.read("없는세션") == []


class TestClaudeTranscriptReader읽기:
    def test_tool_use와_text를_이벤트로_읽는다(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
        path = reader.transcript_path("s1")
        _write_jsonl(path, [
            {
                "timestamp": "2026-09-01T00:00:00Z",
                "type": "assistant",
                "message": {
                    "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "ls -la"}}],
                    "usage": {"output_tokens": 10},
                },
            },
            {
                "timestamp": "2026-09-01T00:00:05Z",
                "type": "user",
                "message": {"content": [{"type": "tool_result"}]},
            },
        ])
        events = reader.read("s1")
        ts0 = datetime(2026, 9, 1, 0, 0, 0, tzinfo=UTC).timestamp()
        ts1 = datetime(2026, 9, 1, 0, 0, 5, tzinfo=UTC).timestamp()
        assert events == [
            TranscriptEvent(ts=ts0, role="assistant", kind="tool_use",
                             brief="Bash ls -la", output_tokens=10),
            TranscriptEvent(ts=ts1, role="user", kind="tool_result",
                             brief="", output_tokens=None),
        ]

    def test_시각을_못읽는_줄은_건너뛴다(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
        path = reader.transcript_path("s2")
        _write_jsonl(path, [
            {"timestamp": None, "type": "assistant", "message": {"content": []}},
            {"timestamp": "2026-09-01T00:00:00Z", "type": "assistant", "message": {"content": []}},
        ])
        events = reader.read("s2")
        assert len(events) == 1

    def test_깨진_json_줄은_건너뛴다(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
        path = reader.transcript_path("s3")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "{ 깨진 줄\n"
            + json.dumps({"timestamp": "2026-09-01T00:00:00Z", "type": "assistant",
                          "message": {"content": []}}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        events = reader.read("s3")
        assert len(events) == 1

    def test_시각순으로_정렬한다(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
        path = reader.transcript_path("s4")
        _write_jsonl(path, [
            {"timestamp": "2026-09-01T00:00:10Z", "type": "assistant", "message": {"content": []}},
            {"timestamp": "2026-09-01T00:00:00Z", "type": "assistant", "message": {"content": []}},
        ])
        events = reader.read("s4")
        assert [e.ts for e in events] == sorted(e.ts for e in events)

    def test_캐시_사용량과_요청id를_읽는다(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
        path = reader.transcript_path("s5")
        _write_jsonl(path, [
            {
                "timestamp": "2026-09-01T00:00:00Z",
                "type": "assistant",
                "requestId": "req-1",
                "message": {
                    "content": [{"type": "text"}],
                    "usage": {
                        "output_tokens": 10,
                        "cache_creation_input_tokens": 100,
                        "cache_read_input_tokens": 50,
                    },
                },
            },
        ])
        events = reader.read("s5")
        assert len(events) == 1
        assert events[0].cache_creation_tokens == 100
        assert events[0].cache_read_tokens == 50
        assert events[0].request_id == "req-1"

    def test_사용량이나_요청id가_없으면_None이다(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
        path = reader.transcript_path("s6")
        _write_jsonl(path, [
            {"timestamp": "2026-09-01T00:00:00Z", "type": "user", "message": {"content": []}},
        ])
        events = reader.read("s6")
        assert events[0].cache_creation_tokens is None
        assert events[0].cache_read_tokens is None
        assert events[0].request_id is None


class TestClaudeTranscriptReader입력토큰:
    """input_tokens must be read: context size is the sum of input, cache_creation,
    cache_read and output tokens of the last assistant turn, so omitting it
    undercounts.
    """

    def test_usage의_input_tokens를_담는다(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_jsonl(reader.transcript_path("s1"), [
            {
                "timestamp": "2026-09-01T00:00:00Z",
                "type": "assistant",
                "message": {
                    "content": [{"type": "text", "text": "답"}],
                    "usage": {
                        "input_tokens": 11,
                        "output_tokens": 22,
                        "cache_creation_input_tokens": 33,
                        "cache_read_input_tokens": 44,
                    },
                },
            },
        ])
        event = reader.read("s1")[0]
        assert event.input_tokens == 11

    def test_usage가_없으면_input_tokens는_None이다(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_jsonl(reader.transcript_path("s1"), [
            {
                "timestamp": "2026-09-01T00:00:00Z",
                "type": "user",
                "message": {"content": [{"type": "text", "text": "질문"}]},
            },
        ])
        assert reader.read("s1")[0].input_tokens is None


class 남의리더(SessionTranscriptReader):
    """Current shape of an externally registered reader: takes workdir, home and spec."""

    def __init__(self, workdir: Path, home: Path | None = None, spec: EngineSpec | None = None) -> None:
        self.workdir = workdir
        self.home = home
        self.spec = spec

    def read(self, session_id: str) -> list[TranscriptEvent]:
        return []


class Test기록리더선택:
    """Transcript format differs per engine, so the reader is chosen by engine name.
    A codex profile must not search Claude transcript paths.
    """

    def test_claude_는_claude_리더를_준다(self, tmp_path: Path) -> None:
        reader = TranscriptReaderRegistry().create("claude", tmp_path)
        assert isinstance(reader, ClaudeTranscriptReader)

    def test_codex_는_claude_기록이_있어도_안_읽는다(self, tmp_path: Path) -> None:
        """An empty result alone does not show codex was skipped (the Claude reader also
        returns an empty list without a file), so a real transcript is created and compared.
        """
        workdir = tmp_path / "work"
        home = tmp_path / "home"
        registry = TranscriptReaderRegistry()

        claude = registry.create("claude", workdir, home=home)
        assert isinstance(claude, ClaudeTranscriptReader)
        path = claude.transcript_path("S1")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({
                "timestamp": "2026-09-14T10:00:00Z",
                "message": {"content": [{"type": "text", "text": "답"}]},
            }) + "\n",
            encoding="utf-8",
        )
        assert claude.read("S1") != []

        assert registry.create("codex", workdir, home=home).read("S1") == []

    def test_모르는_엔진도_빈_기록을_준다(self, tmp_path: Path) -> None:
        """Must not raise: a failed breakdown must not break handling of a request that already finished."""
        reader = TranscriptReaderRegistry().create("남의엔진", tmp_path)
        assert reader.read("어떤세션") == []

    def test_등록을_열어_둔다(self, tmp_path: Path) -> None:
        registry = TranscriptReaderRegistry()
        registry.register("남의엔진", 남의리더)
        assert isinstance(registry.create("남의엔진", tmp_path), 남의리더)

    def test_spec_을_받는_factory에_spec이_그대로_전달된다(self, tmp_path: Path) -> None:
        registry = TranscriptReaderRegistry()
        registry.register("남의엔진", 남의리더)
        spec = EngineSpec.from_dict({"type": "남의엔진", "binary": "x", "model": "m"})
        reader = registry.create("남의엔진", tmp_path, spec=spec)
        assert isinstance(reader, 남의리더)
        assert reader.spec is spec

    def test_spec_이전의_두_인자_factory도_그대로_동작한다(self) -> None:
        """Always passing a third argument would make old-shape factories registered
        externally fail with TypeError at request time, so they are wrapped on registration.
        """
        class 옛리더(SessionTranscriptReader):
            def __init__(self, workdir: Path, home: Path | None = None) -> None:
                self.workdir = workdir

            def read(self, session_id: str) -> list[TranscriptEvent]:
                return []

        registry = TranscriptReaderRegistry()
        registry.register("옛엔진", 옛리더)
        spec = EngineSpec.from_dict({"type": "옛엔진", "binary": "x", "model": "m"})
        assert isinstance(registry.create("옛엔진", Path("/w"), spec=spec), 옛리더)

    def test_spec_은_위치인자로_못_넘긴다(self) -> None:
        """Passed positionally it is confused with the home slot and silently dropped, so
        an isolated profile would see the default home.
        """
        registry = TranscriptReaderRegistry()
        spec = EngineSpec.from_dict({"type": "claude", "binary": "x", "model": "m"})
        with pytest.raises(TypeError):
            registry.create("claude", Path("/w"), None, spec)  # type: ignore[misc]

    def test_등록소끼리_서로_영향이_없다(self, tmp_path: Path) -> None:
        first = TranscriptReaderRegistry()
        first.register("남의엔진", 남의리더)
        assert not isinstance(TranscriptReaderRegistry().create("남의엔진", tmp_path), 남의리더)


def _write_codex_rollout(home: Path, session_id: str, lines: list[dict]) -> Path:
    return _write_codex_rollout_at(home / ".codex" / "sessions", session_id, lines)


def _write_codex_rollout_at(sessions_root: Path, session_id: str, lines: list[dict]) -> Path:
    """Same fixture shape, but rooted directly at a sessions directory —
    for CODEX_HOME isolation, where the root isn't <home>/.codex/sessions."""
    path = sessions_root / "2026" / "09" / "16" / f"rollout-2026-09-16T00-47-42-{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines),
        encoding="utf-8",
    )
    return path


class TestCodexTranscriptReader경로:
    def test_세션id_접미사로_회전본을_찾는다(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        expected = _write_codex_rollout(tmp_path, "세션1", [
            {"timestamp": "2026-09-16T00:47:42Z", "type": "session_meta", "payload": {"session_id": "세션1"}},
        ])
        assert reader.find_transcript_path("세션1") == expected

    def test_회전본이_없으면_None이다(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        (tmp_path / ".codex" / "sessions").mkdir(parents=True)
        assert reader.find_transcript_path("없는세션") is None

    def test_codex_디렉터리_자체가_없으면_None이다(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        assert reader.find_transcript_path("아무거나") is None

    def test_read_파일이_없으면_빈_목록이다(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        assert reader.read("없는세션") == []


class TestCodexTranscriptReader읽기:
    """Fixture shaped like real codex rollout files (originator codex_exec), with
    sensitive prompt and reasoning content removed.
    """

    def test_message를_text로_읽는다(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "s1", [
            {
                "timestamp": "2026-09-15T15:47:42.998Z",
                "type": "response_item",
                "payload": {
                    "type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": "질문"}],
                },
            },
            {
                "timestamp": "2026-09-15T15:47:49.483Z",
                "type": "response_item",
                "payload": {
                    "type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "답"}],
                },
            },
        ])
        events = reader.read("s1")
        assert [(e.role, e.kind, e.brief) for e in events] == [
            ("user", "text", ""),
            ("assistant", "text", ""),
        ]

    def test_reasoning을_thinking으로_assistant_귀속으로_읽는다(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "s2", [
            {
                "timestamp": "2026-09-15T15:47:45.589Z",
                "type": "response_item",
                "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "계획"}]},
            },
        ])
        events = reader.read("s2")
        assert len(events) == 1
        assert events[0].role == "assistant"
        assert events[0].kind == "thinking"

    def test_custom_tool_call과_결과를_tool_use_tool_result로_읽는다(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "s3", [
            {
                "timestamp": "2026-09-15T15:47:53.137Z",
                "type": "response_item",
                "payload": {"type": "custom_tool_call", "name": "exec", "call_id": "call_1",
                            "input": "tools.exec_command({\"cmd\":\"ls -la\"})"},
            },
            {
                "timestamp": "2026-09-15T15:47:53.557Z",
                "type": "response_item",
                "payload": {"type": "custom_tool_call_output", "call_id": "call_1",
                            "output": [{"type": "input_text", "text": "Script completed"}]},
            },
        ])
        events = reader.read("s3")
        assert events[0].role == "assistant"
        assert events[0].kind == "tool_use"
        assert events[0].brief.startswith("exec ")
        assert "ls -la" in events[0].brief
        assert events[1].role == "user"
        assert events[1].kind == "tool_result"

    def test_function_call과_결과를_tool_use_tool_result로_읽는다(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "s4", [
            {
                "timestamp": "2026-09-05T06:35:26.439Z",
                "type": "response_item",
                "payload": {"type": "function_call", "name": "list_threads", "namespace": "mcp__codex_app",
                            "call_id": "call_2", "arguments": "{\"limit\":100}"},
            },
            {
                "timestamp": "2026-09-05T06:35:26.637Z",
                "type": "response_item",
                "payload": {"type": "function_call_output", "call_id": "call_2", "output": "결과"},
            },
        ])
        events = reader.read("s4")
        assert events[0].kind == "tool_use"
        assert events[0].brief.startswith("mcp__codex_app.list_threads")
        assert events[1].kind == "tool_result"

    def test_token_usage_record가_직전_이벤트에_병합된다(self, tmp_path: Path) -> None:
        """Pins cache_write_input_tokens to a non-zero value: with 0, a wrong mapping that
        leaves the old None could not be told apart.
        """
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "s5", [
            {
                "timestamp": "2026-09-15T15:47:53.137Z",
                "type": "response_item",
                "payload": {"type": "custom_tool_call", "name": "exec", "input": "cmd"},
            },
            {
                "timestamp": "2026-09-15T15:47:53.212Z",
                "type": "token_usage_record",
                "payload": {
                    "response_id": "resp_1",
                    "usage": {
                        "input_tokens": 31738, "cached_input_tokens": 6912,
                        "cache_write_input_tokens": 512, "output_tokens": 494,
                        "reasoning_output_tokens": 103, "total_tokens": 32232,
                    },
                },
            },
        ])
        events = reader.read("s5")
        assert len(events) == 1
        event = events[0]
        assert event.kind == "tool_use"  # usage merges onto the existing event, doesn't add a new one
        assert event.input_tokens == 31738
        assert event.cache_read_tokens == 6912
        assert event.cache_creation_tokens == 512
        assert event.output_tokens == 494
        assert event.request_id == "resp_1"

    def test_시각_역순으로_기록된_사용량도_올바른_이벤트에_붙는다(self, tmp_path: Path) -> None:
        """Merging follows file order (the previous event). When that differs from time
        order, sorting after the merge attaches usage to the wrong event. In this file,
        A (ts=0) and B (ts=20) are followed by a usage record (ts=10) that belongs right after A.
        """
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "s11", [
            {
                "timestamp": "2026-09-15T15:00:00.000Z",
                "type": "response_item",
                "payload": {"type": "custom_tool_call", "name": "A", "input": "a"},
            },
            {
                "timestamp": "2026-09-15T15:00:20.000Z",
                "type": "response_item",
                "payload": {"type": "custom_tool_call", "name": "B", "input": "b"},
            },
            {
                "timestamp": "2026-09-15T15:00:10.000Z",
                "type": "token_usage_record",
                "payload": {"response_id": "resp-a", "usage": {"input_tokens": 1, "output_tokens": 2}},
            },
        ])
        events = reader.read("s11")
        assert [e.brief for e in events] == ["A a", "B b"]
        a_event, b_event = events
        assert a_event.request_id == "resp-a"
        assert a_event.output_tokens == 2
        assert b_event.request_id is None
        assert b_event.output_tokens is None

    def test_직전_이벤트가_없으면_사용량은_버려진다(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "s6", [
            {
                "timestamp": "2026-09-15T15:47:53.212Z",
                "type": "token_usage_record",
                "payload": {"response_id": "resp_1", "usage": {"input_tokens": 10, "output_tokens": 5}},
            },
        ])
        assert reader.read("s6") == []

    def test_알수없는_response_item_타입은_건너뛴다(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "s7", [
            {"timestamp": "2026-09-15T15:47:53.212Z", "type": "response_item", "payload": {"type": "웃긴타입"}},
        ])
        assert reader.read("s7") == []

    def test_event_msg와_world_state는_무시한다(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "s8", [
            {"timestamp": "2026-09-15T15:47:42.999Z", "type": "event_msg",
             "payload": {"type": "task_started"}},
            {"timestamp": "2026-09-15T15:47:43.000Z", "type": "world_state", "payload": {}},
            {"timestamp": "2026-09-15T15:47:44.000Z", "type": "response_item",
             "payload": {"type": "message", "role": "user", "content": []}},
        ])
        events = reader.read("s8")
        assert len(events) == 1

    def test_시각순으로_정렬한다(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "s9", [
            {"timestamp": "2026-09-15T15:47:50.000Z", "type": "response_item",
             "payload": {"type": "message", "role": "assistant", "content": []}},
            {"timestamp": "2026-09-15T15:47:40.000Z", "type": "response_item",
             "payload": {"type": "message", "role": "user", "content": []}},
        ])
        events = reader.read("s9")
        assert [e.ts for e in events] == sorted(e.ts for e in events)


class Test기록리더선택_codex:
    def test_codex_는_이제_CodexTranscriptReader_다(self, tmp_path: Path) -> None:
        reader = TranscriptReaderRegistry().create("codex", tmp_path)
        assert isinstance(reader, CodexTranscriptReader)


class TestCodexHome격리:
    """For codex profiles EngineSpec.home_dir is CODEX_HOME itself
    (CodexEnvironmentPolicy in engine/environment.py). It replaces ~/.codex rather
    than nesting under it, so a reader looking at <home>/.codex/sessions would never
    find a transcript in an isolated profile.
    """

    def test_codex_home이_설정되면_그_자리의_sessions를_본다(self, tmp_path: Path) -> None:
        from slack_cli_agent.config.profile import EngineSpec

        real_home = tmp_path / "real-home"
        codex_home = tmp_path / "bot-codex-home"
        # CODEX_HOME replaces ~/.codex outright — sessions live directly at
        # <codex_home>/sessions, not <codex_home>/.codex/sessions.
        expected = _write_codex_rollout_at(codex_home / "sessions", "격리세션", [
            {"timestamp": "2026-09-16T00:00:00Z", "type": "session_meta", "payload": {}},
        ])
        # There must be no file with the same session id under the real $HOME either, so
        # reading the isolated location is told apart from an accidental miss giving an empty list.
        assert not (real_home / ".codex").exists()

        spec = EngineSpec(type="codex", binary=Path("codex"), model="m", home_dir=codex_home)
        registry = TranscriptReaderRegistry()
        reader = registry.create("codex", tmp_path / "work", home=real_home, spec=spec)
        assert isinstance(reader, CodexTranscriptReader)
        assert reader.find_transcript_path("격리세션") == expected

    def test_codex_home이_없으면_기존대로_home_아래_codex를_본다(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        expected = _write_codex_rollout(home, "구프로필세션", [
            {"timestamp": "2026-09-16T00:00:00Z", "type": "session_meta", "payload": {}},
        ])
        registry = TranscriptReaderRegistry()
        reader = registry.create("codex", tmp_path / "work", home=home, spec=None)
        assert isinstance(reader, CodexTranscriptReader)
        assert reader.find_transcript_path("구프로필세션") == expected


class TestClaude스펙_home_dir_전달:
    """HOME_ENV_VAR of ClaudeEnvironmentPolicy is HOME itself, so spec.home_dir is the
    $HOME the process really used. If the registry did not receive the spec, the
    reader would see the real user home.
    """

    def test_claude_스펙의_home_dir을_우선한다(self, tmp_path: Path) -> None:
        from slack_cli_agent.config.profile import EngineSpec

        bot_home = tmp_path / "bot-home"
        wrong_home = tmp_path / "wrong-home"
        spec = EngineSpec(type="claude", binary=Path("claude"), model="m", home_dir=bot_home)
        registry = TranscriptReaderRegistry()
        reader = registry.create("claude", Path("/w"), home=wrong_home, spec=spec)
        assert isinstance(reader, ClaudeTranscriptReader)
        assert reader.transcript_path("s1") == (
            bot_home / ".claude" / "projects" / "-w" / "s1.jsonl"
        )

    def test_스펙이_없으면_전달된_home을_그대로_쓴다(self, tmp_path: Path) -> None:
        registry = TranscriptReaderRegistry()
        reader = registry.create("claude", Path("/w"), home=tmp_path, spec=None)
        assert isinstance(reader, ClaudeTranscriptReader)
        assert reader.transcript_path("s1") == tmp_path / ".claude" / "projects" / "-w" / "s1.jsonl"


class Test병합된사용량을_관찰계산이_기대대로_읽는다:
    """Checks the merged usage from the consumer side: the values detect_retries() and
    TimeBreakdownCalculator in observability.slow_report expect, not the reader's output.
    """

    def test_병합된_usage로_재시도를_감지한다(self, tmp_path: Path) -> None:
        from slack_cli_agent.observability.slow_report import detect_retries

        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "retry1", [
            {"timestamp": "2026-09-16T00:00:00.000Z", "type": "response_item",
             "payload": {"type": "message", "role": "assistant", "content": []}},
            {"timestamp": "2026-09-16T00:00:01.000Z", "type": "token_usage_record",
             "payload": {"response_id": "r1", "usage": {
                 "input_tokens": 10, "cached_input_tokens": 50,
                 "cache_write_input_tokens": 100, "output_tokens": 5}}},
            {"timestamp": "2026-09-16T00:00:10.000Z", "type": "response_item",
             "payload": {"type": "message", "role": "assistant", "content": []}},
            {"timestamp": "2026-09-16T00:00:11.000Z", "type": "token_usage_record",
             "payload": {"response_id": "r2", "usage": {
                 "input_tokens": 10, "cached_input_tokens": 200,
                 "cache_write_input_tokens": 0, "output_tokens": 5}}},
        ])
        events = reader.read("retry1")
        retries = detect_retries(events)
        assert len(retries) == 1
        orphan = next(iter(retries.values()))
        assert orphan == 50

    def test_time_breakdown_calculator가_codex_기록에서_도구_구간을_계산한다(self, tmp_path: Path) -> None:
        from slack_cli_agent.observability.slow_report import TimeBreakdownCalculator

        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "breakdown1", [
            {"timestamp": "2026-09-16T00:00:00.000Z", "type": "response_item",
             "payload": {"type": "custom_tool_call", "name": "exec", "input": "ls"}},
            {"timestamp": "2026-09-16T00:00:05.000Z", "type": "response_item",
             "payload": {"type": "custom_tool_call_output",
                         "output": [{"type": "input_text", "text": "결과"}]}},
        ])
        calculator = TimeBreakdownCalculator(assumed_tokens_per_sec=50.0)
        breakdown = calculator.compute(reader, "breakdown1")
        assert breakdown is not None
        assert breakdown.tool_sec == 5.0
