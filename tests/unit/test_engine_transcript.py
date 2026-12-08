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


class TestClaudeTranscriptReaderPath:
    def test_builds_the_path_from_the_workdir_slug(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/Users/x/proj.name"), home=tmp_path)
        path = reader.transcript_path("세션1")
        assert path == tmp_path / ".claude" / "projects" / "-Users-x-proj-name" / "세션1.jsonl"

    def test_missing_file_gives_empty_list(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
        assert reader.read("없는세션") == []


class TestClaudeTranscriptReaderReading:
    def test_reads_tool_use_and_text_as_events(self, tmp_path: Path) -> None:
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

    def test_skips_line_whose_time_cannot_be_read(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
        path = reader.transcript_path("s2")
        _write_jsonl(path, [
            {"timestamp": None, "type": "assistant", "message": {"content": []}},
            {"timestamp": "2026-09-01T00:00:00Z", "type": "assistant", "message": {"content": []}},
        ])
        events = reader.read("s2")
        assert len(events) == 1

    def test_broken_json_lines_are_skipped(self, tmp_path: Path) -> None:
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

    def test_sorts_in_time_order(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
        path = reader.transcript_path("s4")
        _write_jsonl(path, [
            {"timestamp": "2026-09-01T00:00:10Z", "type": "assistant", "message": {"content": []}},
            {"timestamp": "2026-09-01T00:00:00Z", "type": "assistant", "message": {"content": []}},
        ])
        events = reader.read("s4")
        assert [e.ts for e in events] == sorted(e.ts for e in events)

    def test_reads_cache_usage_and_request_id(self, tmp_path: Path) -> None:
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

    def test_none_if_no_usage_or_request_id(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
        path = reader.transcript_path("s6")
        _write_jsonl(path, [
            {"timestamp": "2026-09-01T00:00:00Z", "type": "user", "message": {"content": []}},
        ])
        events = reader.read("s6")
        assert events[0].cache_creation_tokens is None
        assert events[0].cache_read_tokens is None
        assert events[0].request_id is None


class TestClaudeTranscriptReaderInputTokens:
    """input_tokens must be read: context size is the sum of input, cache_creation,
    cache_read and output tokens of the last assistant turn, so omitting it
    undercounts.
    """

    def test_carries_input_tokens_of_usage(self, tmp_path: Path) -> None:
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

    def test_without_usage_input_tokens_is_none(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_jsonl(reader.transcript_path("s1"), [
            {
                "timestamp": "2026-09-01T00:00:00Z",
                "type": "user",
                "message": {"content": [{"type": "text", "text": "질문"}]},
            },
        ])
        assert reader.read("s1")[0].input_tokens is None


class others_reader(SessionTranscriptReader):
    """Current shape of an externally registered reader: takes workdir, home and spec."""

    def __init__(self, workdir: Path, home: Path | None = None, spec: EngineSpec | None = None) -> None:
        self.workdir = workdir
        self.home = home
        self.spec = spec

    def read(self, session_id: str) -> list[TranscriptEvent]:
        return []


class TestTranscriptReaderSelection:
    """Transcript format differs per engine, so the reader is chosen by engine name.
    A codex profile must not search Claude transcript paths.
    """

    def test_claude_gives_claude_reader(self, tmp_path: Path) -> None:
        reader = TranscriptReaderRegistry().create("claude", tmp_path)
        assert isinstance(reader, ClaudeTranscriptReader)

    def test_codex_does_not_read_even_with_claude_record(self, tmp_path: Path) -> None:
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

    def test_an_unknown_engine_also_gives_an_empty_record(self, tmp_path: Path) -> None:
        """Must not raise: a failed breakdown must not break handling of a request that already finished."""
        reader = TranscriptReaderRegistry().create("남의엔진", tmp_path)
        assert reader.read("어떤세션") == []

    def test_leaves_the_registration_open(self, tmp_path: Path) -> None:
        registry = TranscriptReaderRegistry()
        registry.register("남의엔진", others_reader)
        assert isinstance(registry.create("남의엔진", tmp_path), others_reader)

    def test_spec_is_passed_as_is_to_a_factory_that_receives_spec(self, tmp_path: Path) -> None:
        registry = TranscriptReaderRegistry()
        registry.register("남의엔진", others_reader)
        spec = EngineSpec.from_dict({"type": "남의엔진", "binary": "x", "model": "m"})
        reader = registry.create("남의엔진", tmp_path, spec=spec)
        assert isinstance(reader, others_reader)
        assert reader.spec is spec

    def test_two_argument_factory_from_before_spec_also_works_as_is(self) -> None:
        """Always passing a third argument would make old-shape factories registered
        externally fail with TypeError at request time, so they are wrapped on registration.
        """
        class old_reader(SessionTranscriptReader):
            def __init__(self, workdir: Path, home: Path | None = None) -> None:
                self.workdir = workdir

            def read(self, session_id: str) -> list[TranscriptEvent]:
                return []

        registry = TranscriptReaderRegistry()
        registry.register("옛엔진", old_reader)
        spec = EngineSpec.from_dict({"type": "옛엔진", "binary": "x", "model": "m"})
        assert isinstance(registry.create("옛엔진", Path("/w"), spec=spec), old_reader)

    def test_spec_cannot_be_passed_positionally(self) -> None:
        """Passed positionally it is confused with the home slot and silently dropped, so
        an isolated profile would see the default home.
        """
        registry = TranscriptReaderRegistry()
        spec = EngineSpec.from_dict({"type": "claude", "binary": "x", "model": "m"})
        with pytest.raises(TypeError):
            registry.create("claude", Path("/w"), None, spec)  # type: ignore[misc]

    def test_registries_do_not_affect_each_other(self, tmp_path: Path) -> None:
        first = TranscriptReaderRegistry()
        first.register("남의엔진", others_reader)
        assert not isinstance(TranscriptReaderRegistry().create("남의엔진", tmp_path), others_reader)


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


class TestCodexTranscriptReaderPath:
    def test_finds_rotated_copy_by_session_id_suffix(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        expected = _write_codex_rollout(tmp_path, "세션1", [
            {"timestamp": "2026-09-16T00:47:42Z", "type": "session_meta", "payload": {"session_id": "세션1"}},
        ])
        assert reader.find_transcript_path("세션1") == expected

    def test_none_when_there_is_no_rotated_copy(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        (tmp_path / ".codex" / "sessions").mkdir(parents=True)
        assert reader.find_transcript_path("없는세션") is None

    def test_none_when_codex_directory_itself_absent(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        assert reader.find_transcript_path("아무거나") is None

    def test_missing_read_file_gives_an_empty_list(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        assert reader.read("없는세션") == []


class TestCodexTranscriptReaderReading:
    """Fixture shaped like real codex rollout files (originator codex_exec), with
    sensitive prompt and reasoning content removed.
    """

    def test_reads_message_as_text(self, tmp_path: Path) -> None:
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

    def test_reads_reasoning_as_thinking_with_assistant_attribution(self, tmp_path: Path) -> None:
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

    def test_reads_custom_tool_call_and_result_as_tool_use_tool_result(self, tmp_path: Path) -> None:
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

    def test_reads_function_call_and_result_as_tool_use_tool_result(self, tmp_path: Path) -> None:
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

    def test_token_usage_record_is_merged_into_the_previous_event(self, tmp_path: Path) -> None:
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

    def test_usage_recorded_in_reverse_time_order_attaches_to_correct_event(self, tmp_path: Path) -> None:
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

    def test_without_a_previous_event_the_usage_is_discarded(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "s6", [
            {
                "timestamp": "2026-09-15T15:47:53.212Z",
                "type": "token_usage_record",
                "payload": {"response_id": "resp_1", "usage": {"input_tokens": 10, "output_tokens": 5}},
            },
        ])
        assert reader.read("s6") == []

    def test_unknown_response_item_type_is_skipped(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "s7", [
            {"timestamp": "2026-09-15T15:47:53.212Z", "type": "response_item", "payload": {"type": "웃긴타입"}},
        ])
        assert reader.read("s7") == []

    def test_event_msg_and_world_state_ignored(self, tmp_path: Path) -> None:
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

    def test_sorts_in_time_order(self, tmp_path: Path) -> None:
        reader = CodexTranscriptReader(workdir=Path("/w"), home=tmp_path)
        _write_codex_rollout(tmp_path, "s9", [
            {"timestamp": "2026-09-15T15:47:50.000Z", "type": "response_item",
             "payload": {"type": "message", "role": "assistant", "content": []}},
            {"timestamp": "2026-09-15T15:47:40.000Z", "type": "response_item",
             "payload": {"type": "message", "role": "user", "content": []}},
        ])
        events = reader.read("s9")
        assert [e.ts for e in events] == sorted(e.ts for e in events)


class TestTranscriptReaderSelectionCodex:
    def test_codex_is_now_codex_transcript_reader(self, tmp_path: Path) -> None:
        reader = TranscriptReaderRegistry().create("codex", tmp_path)
        assert isinstance(reader, CodexTranscriptReader)


class TestCodexHomeIsolation:
    """For codex profiles EngineSpec.home_dir is CODEX_HOME itself
    (CodexEnvironmentPolicy in engine/environment.py). It replaces ~/.codex rather
    than nesting under it, so a reader looking at <home>/.codex/sessions would never
    find a transcript in an isolated profile.
    """

    def test_codex_home_set_views_sessions_at_that_slot(self, tmp_path: Path) -> None:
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

    def test_without_codex_home_views_codex_under_home_as_existing(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        expected = _write_codex_rollout(home, "구프로필세션", [
            {"timestamp": "2026-09-16T00:00:00Z", "type": "session_meta", "payload": {}},
        ])
        registry = TranscriptReaderRegistry()
        reader = registry.create("codex", tmp_path / "work", home=home, spec=None)
        assert isinstance(reader, CodexTranscriptReader)
        assert reader.find_transcript_path("구프로필세션") == expected


class TestClaudeSpecHomeDirPassing:
    """HOME_ENV_VAR of ClaudeEnvironmentPolicy is HOME itself, so spec.home_dir is the
    $HOME the process really used. If the registry did not receive the spec, the
    reader would see the real user home.
    """

    def test_claude_spec_home_dir_takes_priority(self, tmp_path: Path) -> None:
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

    def test_uses_passed_home_as_is_without_spec(self, tmp_path: Path) -> None:
        registry = TranscriptReaderRegistry()
        reader = registry.create("claude", Path("/w"), home=tmp_path, spec=None)
        assert isinstance(reader, ClaudeTranscriptReader)
        assert reader.transcript_path("s1") == tmp_path / ".claude" / "projects" / "-w" / "s1.jsonl"


class TestObservationCalcReadsMergedUsageAsExpected:
    """Checks the merged usage from the consumer side: the values detect_retries() and
    TimeBreakdownCalculator in observability.slow_report expect, not the reader's output.
    """

    def test_it_detects_a_retry_with_the_merged_usage(self, tmp_path: Path) -> None:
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

    def test_time_breakdown_calculator_computes_the_tool_segment_from_the_codex_record(self, tmp_path: Path) -> None:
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
