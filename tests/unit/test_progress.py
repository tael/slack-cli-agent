
from __future__ import annotations

import json
from pathlib import Path

import pytest

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.observability.progress import (
    IDLE_TEXT,
    START_TEXT,
    ProgressLogReader,
    ProgressTracker,
    ToolLabelMapper,
    channel_progress_enabled,
)


class TestToolLabelMapper:
    @pytest.fixture
    def mapper(self) -> ToolLabelMapper:
        return ToolLabelMapper()

    def test_a_registered_prefix_returns_the_corresponding_phrase(self, mapper: ToolLabelMapper) -> None:
        assert mapper.label_for("Read") == "파일 읽는 중"
        assert mapper.label_for("Bash") == "명령 실행 중"

    def test_mcp_tool_builds_the_phrase_from_the_server_name(self, mapper: ToolLabelMapper) -> None:
        assert mapper.label_for("mcp__새서버__무엇") == "새서버 조회 중"

    def test_mcp_server_in_the_table_uses_its_dedicated_phrase(self, mapper: ToolLabelMapper) -> None:
        assert mapper.label_for("mcp__github__search_code") == "깃헙 코드 보는 중"

    def test_returns_as_lookup_in_progress_if_server_name_cannot_be_split(self, mapper: ToolLabelMapper) -> None:
        assert mapper.label_for("mcp__") == "조회 중"

    @pytest.mark.parametrize(
        ("tool", "label"),
        [
            # codex — item.type
            ("command_execution", "명령 실행 중"),
            ("file_change", "파일 고치는 중"),
            ("web_search", "웹 찾는 중"),
            ("agent_message", "답 쓰는 중"),
            ("agent_response", "답 쓰는 중"),
            # agy: step_update.tool_name (tool list of the init event)
            ("run_command", "명령 실행 중"),
            ("view_file", "파일 읽는 중"),
            ("grep_search", "코드 찾는 중"),
            ("find_by_name", "파일 찾는 중"),
            ("list_dir", "파일 찾는 중"),
            ("replace_file_content", "파일 고치는 중"),
            ("multi_replace_file_content", "파일 고치는 중"),
            ("write_to_file", "파일 쓰는 중"),
            ("search_web", "웹 찾는 중"),
            ("read_url_content", "웹 문서 읽는 중"),
            ("invoke_subagent", "따로 조사 돌리는 중"),
            ("browser_subagent", "따로 조사 돌리는 중"),
            ("open_browser_url", "브라우저로 화면 보는 중"),
            ("browser_click_element", "브라우저로 화면 보는 중"),
            ("manage_task", "할 일 정리 중"),
        ],
    )
    def test_codex_and_gemini_tools_are_translated_with_same_phrase(
        self, mapper: ToolLabelMapper, tool: str, label: str
    ) -> None:
        assert mapper.label_for(tool) == label

    def test_an_unknown_tool_gets_the_default_phrase(self, mapper: ToolLabelMapper) -> None:
        assert mapper.label_for("무엇인지모를도구") == "확인하는 중"

    def test_empty_name_is_also_default_phrase(self, mapper: ToolLabelMapper) -> None:
        assert mapper.label_for("") == "확인하는 중"


class TestNameNotInTableIsKept:
    """Unknown names silently fall back; report them so a renamed CLI tool gets noticed."""

    def test_reports_names_not_in_the_table(self) -> None:
        seen_item: list[str] = []
        mapper = ToolLabelMapper(on_unknown=seen_item.append)
        assert mapper.label_for("모르는도구") == "확인하는 중"
        assert seen_item == ["모르는도구"]

    def test_same_name_is_notified_once(self) -> None:
        """Progress display runs several times per request; recording each would flood the ledger."""
        seen_item: list[str] = []
        mapper = ToolLabelMapper(on_unknown=seen_item.append)
        for _ in range(5):
            mapper.label_for("모르는도구")
        mapper.label_for("또모르는도구")
        assert seen_item == ["모르는도구", "또모르는도구"]

    def test_does_not_report_names_in_the_table(self) -> None:
        seen_item: list[str] = []
        mapper = ToolLabelMapper(on_unknown=seen_item.append)
        mapper.label_for("Read")
        mapper.label_for("command_execution")
        assert seen_item == []

    def test_empty_name_is_not_notified(self) -> None:
        seen_item: list[str] = []
        mapper = ToolLabelMapper(on_unknown=seen_item.append)
        mapper.label_for("")
        assert seen_item == []

    def test_an_unknown_mcp_server_is_not_notified(self) -> None:
        seen_item: list[str] = []
        mapper = ToolLabelMapper(on_unknown=seen_item.append)
        assert mapper.label_for("mcp__새서버__무엇") == "새서버 조회 중"
        assert seen_item == []


class TestProgressLogReader:
    def _write_lines(self, path: Path, tools: list[str]) -> None:
        path.write_text(
            "".join(json.dumps({"tool": t}, ensure_ascii=False) + "\n" for t in tools),
            encoding="utf-8",
        )

    def test_reads_past_non_ascii_line(self, tmp_path: Path) -> None:
        """Counting offsets in characters but advancing in bytes runs ahead and cuts the
        tail. Names not in the table are used as is, so non-ASCII names can appear any time.
        """
        log_path = tmp_path / "s0.log"
        self._write_lines(log_path, ["한글도구"])
        reader = ProgressLogReader()
        assert reader.read_new_labels(log_path) == ["확인하는 중"]
        self._write_lines(log_path, ["한글도구", "Bash"])
        assert reader.read_new_labels(log_path) == ["명령 실행 중"]

    def test_missing_file_gives_empty_list(self, tmp_path: Path) -> None:
        reader = ProgressLogReader()
        assert reader.read_new_labels(tmp_path / "없음.log") == []

    def test_changes_to_step_phrase_only_by_new_lines(self, tmp_path: Path) -> None:
        log_path = tmp_path / "s1.log"
        self._write_lines(log_path, ["Read", "Bash"])
        reader = ProgressLogReader()
        assert reader.read_new_labels(log_path) == ["파일 읽는 중", "명령 실행 중"]
        assert reader.read_new_labels(log_path) == []

    def test_consecutive_identical_steps_are_collapsed_into_one(self, tmp_path: Path) -> None:
        log_path = tmp_path / "s1.log"
        self._write_lines(log_path, ["Read", "Read", "Bash", "Bash", "Read"])
        reader = ProgressLogReader()
        assert reader.read_new_labels(log_path) == ["파일 읽는 중", "명령 실행 중", "파일 읽는 중"]

    def test_trims_even_if_same_as_last_step_of_previous_tick(self, tmp_path: Path) -> None:
        log_path = tmp_path / "s1.log"
        self._write_lines(log_path, ["Read"])
        reader = ProgressLogReader()
        assert reader.read_new_labels(log_path) == ["파일 읽는 중"]
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"tool": "Read"}) + "\n")
        assert reader.read_new_labels(log_path) == []

    def test_defers_truncated_last_line_to_next_tick(self, tmp_path: Path) -> None:
        log_path = tmp_path / "s1.log"
        log_path.write_text(json.dumps({"tool": "Read"}) + "\n", encoding="utf-8")
        reader = ProgressLogReader()
        assert reader.read_new_labels(log_path) == ["파일 읽는 중"]
        with open(log_path, "a", encoding="utf-8") as f:
            f.write('{"tool": "Ba')
        assert reader.read_new_labels(log_path) == []
        with open(log_path, "a", encoding="utf-8") as f:
            f.write('sh"}\n')
        assert reader.read_new_labels(log_path) == ["명령 실행 중"]

    def test_reset_initializes_the_offset_and_the_last_step(self, tmp_path: Path) -> None:
        log_path = tmp_path / "s1.log"
        self._write_lines(log_path, ["Read"])
        reader = ProgressLogReader()
        reader.read_new_labels(log_path)
        reader.reset()
        assert reader.read_new_labels(log_path) == ["파일 읽는 중"]

    def test_broken_lines_are_skipped(self, tmp_path: Path) -> None:
        log_path = tmp_path / "s1.log"
        log_path.write_text("이건 json이 아니다\n" + json.dumps({"tool": "Read"}) + "\n",
                             encoding="utf-8")
        reader = ProgressLogReader()
        assert reader.read_new_labels(log_path) == ["파일 읽는 중"]


class TestProgressTracker:
    @pytest.fixture
    def clock(self) -> dict:
        return {"now": 1_700_000_000.0}

    @pytest.fixture
    def tracker(self, clock: dict) -> ProgressTracker:
        settings = RuntimeSettings(progress_idle_sec=45)
        return ProgressTracker(settings, now=lambda: clock["now"])

    def test_start_returns_the_start_phrase(self, tracker: ProgressTracker) -> None:
        assert tracker.start() == START_TEXT

    def test_without_a_log_path_there_is_no_new_step(self, tracker: ProgressTracker) -> None:
        tracker.start()
        assert tracker.poll(None) == []

    def test_returns_new_step_as_is_if_present(
        self, tracker: ProgressTracker, tmp_path: Path
    ) -> None:
        tracker.start()
        log_path = tmp_path / "s1.log"
        log_path.write_text(json.dumps({"tool": "Bash"}) + "\n", encoding="utf-8")
        assert tracker.poll(log_path) == ["명령 실행 중"]

    def test_emits_nothing_when_idle_time_not_exceeded(
        self, tracker: ProgressTracker, clock: dict, tmp_path: Path
    ) -> None:
        tracker.start()
        clock["now"] += 10
        assert tracker.poll(tmp_path / "없음.log") == []

    def test_emits_one_line_when_idle_time_exceeded(
        self, tracker: ProgressTracker, clock: dict, tmp_path: Path
    ) -> None:
        tracker.start()
        clock["now"] += 46
        assert tracker.poll(tmp_path / "없음.log") == [IDLE_TEXT]
        clock["now"] += 1
        assert tracker.poll(tmp_path / "없음.log") == []

    def test_before_start_poll_outputs_nothing(self, tracker: ProgressTracker) -> None:
        assert tracker.poll(None) == []

    def test_starting_new_request_resets_previous_log_read_position(
        self, tracker: ProgressTracker, tmp_path: Path
    ) -> None:
        log_path = tmp_path / "s1.log"
        log_path.write_text(json.dumps({"tool": "Read"}) + "\n", encoding="utf-8")
        tracker.start()
        assert tracker.poll(log_path) == ["파일 읽는 중"]
        tracker.start()
        assert tracker.poll(log_path) == ["파일 읽는 중"]


class TestChannelProgressEnabled:
    def test_on_without_config(self) -> None:
        assert channel_progress_enabled(None) is True

    def test_missing_progress_key_is_on(self) -> None:
        config = ChannelConfig.from_dict("C1", {})
        assert channel_progress_enabled(config) is True

    def test_progress_true_is_on(self) -> None:
        config = ChannelConfig.from_dict("C1", {"progress": True})
        assert channel_progress_enabled(config) is True

    def test_progress_false_is_off(self) -> None:
        config = ChannelConfig.from_dict("C1", {"progress": False})
        assert channel_progress_enabled(config) is False


class TestProgressDisplayOnByDefault:
    """Opt-in left long tasks with no indicator, so the default must be on."""

    def test_writing_nothing_turns_it_on(self) -> None:
        from slack_cli_agent.config.channel import ChannelConfig

        assert ChannelConfig(channel_id="C1").progress is True

    def test_an_unregistered_channel_is_also_turned_on(self) -> None:
        from slack_cli_agent.observability.progress import channel_progress_enabled

        assert channel_progress_enabled(None) is True

    def test_turning_off_requires_being_explicit(self) -> None:
        from slack_cli_agent.config.channel import ChannelConfig
        from slack_cli_agent.observability.progress import channel_progress_enabled

        assert channel_progress_enabled(ChannelConfig(channel_id="C1", progress=False)) is False


class TestBashProgram:
    def test_a_known_program_names_the_step_and_the_rest_stays_hidden(self, tmp_path: Path) -> None:
        import json as _json

        from slack_cli_agent.observability.progress import ProgressLogReader
        from slack_cli_agent.observability.progress_hook import record

        log = tmp_path / "p.jsonl"
        record(log, _json.dumps({"tool_name": "Bash", "tool_input": {"command": "TOKEN=abc git push origin"}}))
        record(log, _json.dumps({"tool_name": "Bash", "tool_input": {"command": "./deploy.sh --key s3cret"}}))
        text = log.read_text(encoding="utf-8")
        assert "abc" not in text and "s3cret" not in text and "deploy" not in text
        assert ProgressLogReader().read_new_labels(log) == ["git 실행 중", "명령 실행 중"]
