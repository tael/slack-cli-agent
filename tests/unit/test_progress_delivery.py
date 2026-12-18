"""Layers that actually deliver progress: hook records, polling session, Slack sinks, wiring."""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from slack_sdk.errors import SlackClientError

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.guard.plan_agent import PLANNER_NAME
from slack_cli_agent.observability.progress import (
    IDLE_TEXT,
    START_TEXT,
    ProgressCoordinator,
    ProgressSession,
    ProgressTracker,
    WorkerLine,
)
from slack_cli_agent.observability.progress_hook import record
from slack_cli_agent.slack.progress import (
    DONE_TITLE,
    FAILED_TITLE,
    MAX_LINES,
    FallbackProgressSink,
    ProgressStreamUnavailable,
    SlackAgentStatusProgressSink,
    SlackProgressSink,
    SlackStreamingProgressSink,
    SlackTaskCardProgressSink,
    StatusWithCardProgressSink,
)


class FakeSink:
    def __init__(self) -> None:
        self.opened: list[str] = []
        self.lines: list[str] = []
        self.closed = 0
        self.failed = 0

    def fail(self) -> None:
        self.failed += 1

    def open(self, text: str) -> None:
        self.opened.append(text)

    def append(self, lines: Any) -> None:
        self.lines.extend(lines)

    def close(self) -> None:
        self.closed += 1


class RaisingSink(FakeSink):
    def open(self, text: str) -> None:
        raise SlackClientError("열기 실패")

    def append(self, lines: Any) -> None:
        raise SlackClientError("갱신 실패")

    def close(self) -> None:
        raise SlackClientError("닫기 실패")


class TestProgressHook:
    def test_appends_tool_names_as_a_single_line(self, tmp_path: Path) -> None:
        log_path = tmp_path / "s.log"
        record(log_path, json.dumps({"tool_name": "Read"}))
        record(log_path, json.dumps({"tool_name": "Bash"}))
        assert [json.loads(line)["tool"] for line in log_path.read_text().splitlines()] == [
            "Read", "Bash",
        ]

    def test_planner_call_writes_no_progress_line(self, tmp_path: Path) -> None:
        log_path = tmp_path / "s.log"
        record(log_path, json.dumps({"tool_name": "Agent", "tool_input": {"subagent_type": PLANNER_NAME}}))
        assert not log_path.exists()
        record(log_path, json.dumps({"tool_name": "Agent", "tool_input": {"subagent_type": "lookup"}}))
        assert [json.loads(line)["tool"] for line in log_path.read_text().splitlines()] == ["Agent"]

    def test_writes_nothing_if_there_are_no_tool_names(self, tmp_path: Path) -> None:
        log_path = tmp_path / "s.log"
        record(log_path, json.dumps({"session_id": "abc"}))
        assert not log_path.exists()

    def test_does_not_raise_an_exception_on_broken_input(self, tmp_path: Path) -> None:
        # A failing hook is reported by the engine as a tool-call error in its answer.
        record(tmp_path / "s.log", "json 이 아니다")

    def test_unwritable_path_raises_no_exception(self, tmp_path: Path) -> None:
        record(tmp_path / "없는디렉터리" / "s.log", json.dumps({"tool_name": "Read"}))


class TestWorkerFieldsInHook:
    def _meta(self, tmp_path: Path, agent_id: str, **fields: str) -> str:
        transcript = tmp_path / "sess.jsonl"
        meta_dir = tmp_path / "sess" / "subagents"
        meta_dir.mkdir(parents=True)
        (meta_dir / f"agent-{agent_id}.meta.json").write_text(json.dumps(fields), encoding="utf-8")
        return str(transcript)

    def test_main_session_call_has_no_worker_fields(self, tmp_path: Path) -> None:
        log_path = tmp_path / "s.log"
        record(log_path, json.dumps({"tool_name": "Read"}))
        assert json.loads(log_path.read_text()) == {"tool": "Read"}

    def test_subagent_call_records_id_type_and_meta_description(self, tmp_path: Path) -> None:
        transcript = self._meta(tmp_path, "a1b2", agentType="web-fetch", description="권리 확인")
        log_path = tmp_path / "s.log"
        record(log_path, json.dumps({
            "tool_name": "WebFetch", "agent_id": "a1b2", "agent_type": "web-fetch",
            "transcript_path": transcript,
        }))
        assert json.loads(log_path.read_text()) == {
            "tool": "WebFetch", "agent_id": "a1b2", "agent_type": "web-fetch", "description": "권리 확인",
        }

    def test_type_falls_back_to_meta_and_missing_meta_leaves_description_out(self, tmp_path: Path) -> None:
        transcript = self._meta(tmp_path, "a1b2", agentType="Explore", description="")
        log_path = tmp_path / "s.log"
        record(log_path, json.dumps({"tool_name": "Grep", "agent_id": "a1b2", "transcript_path": transcript}))
        record(log_path, json.dumps({"tool_name": "Grep", "agent_id": "zz", "transcript_path": transcript}))
        first, second = (json.loads(line) for line in log_path.read_text().splitlines())
        assert first == {"tool": "Grep", "agent_id": "a1b2", "agent_type": "Explore"}
        assert second == {"tool": "Grep", "agent_id": "zz"}


class TestWorkerGrouping:
    def _read(self, tmp_path: Path, entries: list[dict[str, str]]) -> list[str]:
        from slack_cli_agent.observability.progress import ProgressLogReader

        log_path = tmp_path / "s.log"
        log_path.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries), encoding="utf-8")
        return ProgressLogReader().read_new_labels(log_path)

    def test_worker_lines_carry_header_and_label_and_main_lines_stay_plain(self, tmp_path: Path) -> None:
        out = self._read(tmp_path, [
            {"tool": "Read"},
            {"tool": "Grep", "agent_id": "a1", "agent_type": "Explore", "description": "코드 조사"},
            {"tool": "Grep", "agent_id": "a1", "agent_type": "Explore", "description": "코드 조사"},
            {"tool": "Bash", "agent_id": "a2", "agent_type": "coder"},
        ])
        assert out == ["파일 읽는 중", "Explore · 코드 조사 └ 코드 찾는 중", "coder └ 명령 실행 중"]
        assert not isinstance(out[0], WorkerLine)
        assert isinstance(out[1], WorkerLine)
        assert (out[1].agent_id, out[1].header, out[1].label) == ("a1", "Explore · 코드 조사", "코드 찾는 중")


class TestProgressSession:
    def _session(self, sink: Any, log_path: Path, tick: float = 0.01) -> ProgressSession:
        settings = RuntimeSettings(progress_tick_sec=tick, progress_idle_sec=1000)
        return ProgressSession(ProgressTracker(settings), sink, log_path, tick)

    def _wait_for(self, predicate: Any, timeout: float = 2.0) -> bool:
        deadline = threading.Event()
        for _ in range(int(timeout / 0.01)):
            if predicate():
                return True
            deadline.wait(0.01)
        return predicate()

    def test_start_emits_start_phrase(self, tmp_path: Path) -> None:
        sink = FakeSink()
        session = self._session(sink, tmp_path / "s.log")
        session.start()
        session.stop()
        assert sink.opened == [START_TEXT]
        assert sink.closed == 1

    def test_clears_lines_of_previous_request_and_starts(self, tmp_path: Path) -> None:
        # On a resumed session the previous request's hook lines are still in the file.
        log_path = tmp_path / "s.log"
        log_path.write_text(json.dumps({"tool": "Read"}) + "\n", encoding="utf-8")
        session = self._session(FakeSink(), log_path)
        session.start()
        assert log_path.read_text() == ""
        session.stop()

    def test_line_written_by_the_hook_goes_out_as_a_step_phrase(self, tmp_path: Path) -> None:
        log_path = tmp_path / "s.log"
        sink = FakeSink()
        session = self._session(sink, log_path)
        session.start()
        record(log_path, json.dumps({"tool_name": "Bash"}))
        assert self._wait_for(lambda: sink.lines == ["명령 실행 중"])
        session.stop()

    def test_removes_the_log_file_when_finished(self, tmp_path: Path) -> None:
        log_path = tmp_path / "s.log"
        session = self._session(FakeSink(), log_path)
        session.start()
        session.stop()
        assert not log_path.exists()

    def test_no_exception_raised_even_if_display_mark_fails(self, tmp_path: Path) -> None:
        # Progress display is a bonus: a finished answer must not die from a display failure.
        session = self._session(RaisingSink(), tmp_path / "s.log")
        session.start()
        session.stop()


class TestProgressCoordinator:
    def _coordinator(self, tmp_path: Path, sink: Any) -> ProgressCoordinator:
        return ProgressCoordinator(
            settings=RuntimeSettings(progress_tick_sec=0.01),
            sink_factory=lambda channel, thread_ts, user: sink,
            log_dir=tmp_path,
        )

    def test_a_channel_with_progress_display_off_has_no_log_path(self, tmp_path: Path) -> None:
        coordinator = self._coordinator(tmp_path, FakeSink())
        config = ChannelConfig.from_dict("C1", {"progress": False})
        assert coordinator.log_path_for(config, "C1", "1.0") is None

    def test_channel_without_config_still_gets_log_path(self, tmp_path: Path) -> None:
        """Unregistered is not a request for a quiet thread; the bot answers mentions there too."""
        coordinator = self._coordinator(tmp_path, FakeSink())
        assert coordinator.log_path_for(None, "C1", "1.0") is not None

    def test_enabled_channel_gives_different_path_per_request(self, tmp_path: Path) -> None:
        coordinator = self._coordinator(tmp_path, FakeSink())
        config = ChannelConfig.from_dict("C1", {"progress": True})
        first = coordinator.log_path_for(config, "C1", "1.0")
        second = coordinator.log_path_for(config, "C1", "2.0")
        assert first is not None and second is not None and first != second

    def test_without_a_log_path_the_display_mark_is_not_opened(self, tmp_path: Path) -> None:
        sink = FakeSink()
        coordinator = self._coordinator(tmp_path, sink)
        with coordinator.session("C1", "1.0", "U1", None):
            pass
        assert sink.opened == []

    def test_with_a_log_path_the_display_mark_is_open_during_the_interval(self, tmp_path: Path) -> None:
        sink = FakeSink()
        coordinator = self._coordinator(tmp_path, sink)
        with coordinator.session("C1", "1.0", "U1", tmp_path / "s.log"):
            deadline = time.time() + 2.0
            while not sink.opened and time.time() < deadline:
                time.sleep(0.01)
            assert sink.opened == [START_TEXT]
            assert sink.closed == 0
        assert sink.closed == 1

    def test_leaves_tool_names_not_in_the_table_in_the_ledger(self, tmp_path: Path) -> None:
        """The coordinator passes its audit hook through to the tool-name mapper."""
        audit_records: list[tuple[str, dict[str, Any]]] = []
        log = tmp_path / "s.log"
        coordinator = ProgressCoordinator(
            settings=RuntimeSettings(progress_tick_sec=0.01),
            sink_factory=lambda channel, thread_ts, user: FakeSink(),
            log_dir=tmp_path,
            audit=lambda kind, **fields: audit_records.append((kind, fields)),
        )
        with coordinator.session("C1", "1.0", "U1", log):
            record(log, json.dumps({"tool_name": "새로생긴도구"}))
            deadline = time.time() + 2.0
            while not audit_records and time.time() < deadline:
                time.sleep(0.01)
        assert [kind for kind, _ in audit_records] == ["progress_unknown_tool"]
        assert audit_records[0][1]["tool"] == "새로생긴도구"

    def test_closes_display_mark_even_if_exception_raised_within_section(self, tmp_path: Path) -> None:
        sink = FakeSink()
        coordinator = self._coordinator(tmp_path, sink)
        with pytest.raises(RuntimeError), coordinator.session("C1", "1.0", "U1", tmp_path / "s.log"):
            raise RuntimeError("엔진 실패")
        assert sink.closed == 1
        assert sink.failed == 1

    def test_failed_callback_reaches_the_sink_before_close(self, tmp_path: Path) -> None:
        sink = FakeSink()
        coordinator = self._coordinator(tmp_path, sink)
        with coordinator.session("C1", "1.0", "U1", tmp_path / "s.log", failed=lambda: True):
            pass
        assert sink.failed == 1
        assert sink.closed == 1

    def test_normal_exit_does_not_mark_failed(self, tmp_path: Path) -> None:
        sink = FakeSink()
        coordinator = self._coordinator(tmp_path, sink)
        with coordinator.session("C1", "1.0", "U1", tmp_path / "s.log"):
            pass
        assert sink.failed == 0
        assert sink.closed == 1


class FakeClient:
    def __init__(
        self, fail_update: bool = False, fail_stream: str = "", fail_blocks: bool = False,
    ) -> None:
        self.posted: list[dict[str, Any]] = []
        self.updated: list[dict[str, Any]] = []
        self.deleted: list[dict[str, Any]] = []
        self.started: list[dict[str, Any]] = []
        self.appended: list[dict[str, Any]] = []
        self.stopped: list[dict[str, Any]] = []
        self._fail_update = fail_update
        # "" streams fine; a name rejects only that call, since failing at start and failing
        # mid-stream take different fallback paths.
        self._fail_stream = fail_stream
        # A workspace without task_card rejects the post with invalid_blocks.
        self._fail_blocks = fail_blocks

    def chat_startStream(self, **kwargs: Any) -> dict[str, str]:
        if self._fail_stream == "start":
            raise SlackClientError("스트리밍 권한 없음")
        # Slack rejects missing arguments with missing_recipient_team_id; a lenient fake would
        # hide that regression.
        for required in ("recipient_team_id", "recipient_user_id"):
            if not kwargs.get(required):
                raise SlackClientError(f"missing_{required}")
        self.started.append(kwargs)
        return {"ts": "333.444"}

    def chat_appendStream(self, **kwargs: Any) -> dict[str, str]:
        if self._fail_stream == "append":
            raise SlackClientError("스트리밍 거부")
        self.appended.append(kwargs)
        return {"ts": kwargs["ts"]}

    def chat_stopStream(self, **kwargs: Any) -> dict[str, str]:
        self.stopped.append(kwargs)
        return {"ts": kwargs["ts"]}

    def chat_postMessage(self, **kwargs: Any) -> dict[str, str]:
        if self._fail_blocks and kwargs.get("blocks"):
            raise SlackClientError("invalid_blocks")
        self.posted.append(kwargs)
        return {"ts": "111.222"}

    def chat_update(self, **kwargs: Any) -> dict[str, str]:
        if self._fail_update:
            raise SlackClientError("갱신 거부")
        if self._fail_blocks and kwargs.get("blocks"):
            raise SlackClientError("invalid_blocks")
        self.updated.append(kwargs)
        return {"ts": kwargs["ts"]}

    def chat_delete(self, **kwargs: Any) -> dict[str, str]:
        self.deleted.append(kwargs)
        return {"ts": kwargs["ts"]}


class TestSlackProgressSink:
    def test_posts_only_one_item_in_thread_and_rewrites_same_item(self) -> None:
        client = FakeClient()
        sink = SlackProgressSink(client, "C1", "1.0", "이카리 신지")
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        sink.append(["명령 실행 중"])
        assert len(client.posted) == 1
        assert client.posted[0]["thread_ts"] == "1.0"
        assert [call["ts"] for call in client.updated] == ["111.222", "111.222"]
        assert client.updated[-1]["text"] == f"{START_TEXT}\n파일 읽는 중\n명령 실행 중"

    def test_dm_not_attached_as_thread(self) -> None:
        # Same rule as the publish layer: a DM has no thread to reply in.
        client = FakeClient()
        SlackProgressSink(client, "D1", "1.0").open(START_TEXT)
        assert "thread_ts" not in client.posted[0]

    def test_when_there_are_too_many_lines_the_oldest_are_dropped_first(self) -> None:
        client = FakeClient()
        sink = SlackProgressSink(client, "C1", "1.0")
        sink.open(START_TEXT)
        sink.append([f"단계 {i}" for i in range(MAX_LINES + 10)])
        text = client.updated[-1]["text"]
        assert len(text.splitlines()) == MAX_LINES
        assert START_TEXT not in text

    def test_when_finished_clears_the_display_mark(self) -> None:
        client = FakeClient()
        sink = SlackProgressSink(client, "C1", "1.0")
        sink.open(START_TEXT)
        sink.close()
        assert client.deleted == [{"channel": "C1", "ts": "111.222"}]

    def test_closing_twice_deletes_only_once(self) -> None:
        client = FakeClient()
        sink = SlackProgressSink(client, "C1", "1.0")
        sink.open(START_TEXT)
        sink.close()
        sink.close()
        assert len(client.deleted) == 1

    def test_if_could_not_open_neither_updates_nor_deletes(self) -> None:
        client = FakeClient()
        sink = SlackProgressSink(client, "C1", "1.0")
        sink.append([IDLE_TEXT])
        sink.close()
        assert client.updated == [] and client.deleted == []


def _card_of(kwargs: dict[str, Any]) -> dict[str, Any]:
    return kwargs["blocks"][0]


def _bullets(card: dict[str, Any]) -> list[str]:
    return [
        item["elements"][0]["text"]
        for item in card["details"]["elements"][0]["elements"]
    ]


class TestSlackTaskCardProgressSink:
    def test_posts_one_card_and_puts_the_current_step_in_the_title(self) -> None:
        client = FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0", "이카리 신지")
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        sink.append(["명령 실행 중"])
        assert len(client.posted) == 1
        assert client.posted[0]["thread_ts"] == "1.0"
        card = _card_of(client.updated[-1])
        assert card["type"] == "task_card"
        assert card["status"] == "in_progress"
        assert card["title"] == "명령 실행 중"
        assert _bullets(card) == [START_TEXT, "파일 읽는 중", "명령 실행 중"]

    def test_rewriting_keeps_same_task_id(self) -> None:
        # A changed task_id makes Slack treat it as a different task.
        client = FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0")
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        sink.close()
        ids = {_card_of(call)["task_id"] for call in client.posted + client.updated}
        assert len(ids) == 1

    def test_when_finished_it_is_left_as_a_done_card(self) -> None:
        client = FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0")
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        sink.close()
        card = _card_of(client.updated[-1])
        assert card["status"] == "complete"
        assert card["title"] == DONE_TITLE
        assert _bullets(card) == [START_TEXT, "파일 읽는 중"]
        assert client.deleted == []

    def test_failed_request_is_left_as_an_error_card(self) -> None:
        client = FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0")
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        sink.fail()
        sink.close()
        card = _card_of(client.updated[-1])
        assert card["status"] == "error"
        assert card["title"] == FAILED_TITLE
        assert _bullets(card) == [START_TEXT, "파일 읽는 중"]
        assert client.deleted == []

    def test_done_title_is_distinct_from_an_answer(self) -> None:
        assert "진행 내역" in DONE_TITLE
        assert "진행 내역" in FAILED_TITLE

    def test_deletes_if_decided_not_to_keep(self) -> None:
        client = FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0", keep_on_close=False)
        sink.open(START_TEXT)
        sink.close()
        assert client.deleted == [{"channel": "C1", "ts": "111.222"}]

    def test_closing_twice_finalizes_only_once(self) -> None:
        client = FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0")
        sink.open(START_TEXT)
        sink.close()
        sink.close()
        assert len([c for c in client.updated if _card_of(c)["status"] == "complete"]) == 1

    def test_dm_not_attached_as_thread(self) -> None:
        client = FakeClient()
        SlackTaskCardProgressSink(client, "D1", "1.0").open(START_TEXT)
        assert "thread_ts" not in client.posted[0]

    def test_when_there_are_too_many_lines_the_oldest_are_dropped_first(self) -> None:
        client = FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0")
        sink.open(START_TEXT)
        sink.append([f"단계 {i}" for i in range(MAX_LINES + 10)])
        bullets = _bullets(_card_of(client.updated[-1]))
        assert len(bullets) == MAX_LINES
        assert START_TEXT not in bullets

    def test_opens_multiple_taken_over_lines_as_separate_items(self) -> None:
        # On fallback, FallbackProgressSink hands over everything shown so far as one string.
        client = FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0")
        sink.open(f"{START_TEXT}\n파일 읽는 중")
        card = _card_of(client.posted[0])
        assert _bullets(card) == [START_TEXT, "파일 읽는 중"]
        assert card["title"] == "파일 읽는 중"

    def test_if_could_not_open_neither_updates_nor_deletes(self) -> None:
        client = FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0")
        sink.append([IDLE_TEXT])
        sink.close()
        assert client.updated == [] and client.deleted == []

    def test_card_rejection_switches_to_rewriting(self) -> None:
        client = FakeClient(fail_blocks=True)
        sink = FallbackProgressSink(
            lambda: SlackTaskCardProgressSink(client, "C1", "1.0", "이카리 신지"),
            lambda: SlackProgressSink(client, "C1", "1.0", "이카리 신지"),
        )
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        assert "blocks" not in client.posted[-1]
        assert client.updated[-1]["text"] == f"{START_TEXT}\n파일 읽는 중"


def _worker(agent_id: str, header: str, label: str) -> WorkerLine:
    return WorkerLine(agent_id, header, label)


class TestTaskCardWorkers:
    def test_each_worker_gets_a_header_and_its_latest_tool_line(self) -> None:
        client = FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0")
        sink.open(START_TEXT)
        sink.append([_worker("a1", "Explore · 코드 조사", "파일 읽는 중"), _worker("a2", "coder", "명령 실행 중")])
        sink.append([_worker("a1", "Explore · 코드 조사", "코드 찾는 중")])
        card = _card_of(client.updated[-1])
        assert _bullets(card) == [
            START_TEXT, "coder", "└ 명령 실행 중", "Explore · 코드 조사", "└ 코드 찾는 중",
        ]
        assert card["title"] == "코드 찾는 중"

    def test_main_lines_stay_as_before_beside_workers(self) -> None:
        client = FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0")
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중", _worker("a1", "Explore", "코드 찾는 중")])
        assert _bullets(_card_of(client.updated[-1])) == [
            START_TEXT, "파일 읽는 중", "Explore", "└ 코드 찾는 중",
        ]

    def test_update_is_skipped_when_the_card_would_not_change(self) -> None:
        client = FakeClient()
        sink = SlackTaskCardProgressSink(client, "C1", "1.0")
        sink.open(START_TEXT)
        sink.append([_worker("a1", "Explore", "코드 찾는 중")])
        sink.append([_worker("a1", "Explore", "코드 찾는 중")])
        sink.append([])
        assert len(client.updated) == 1


class StatusClient(FakeClient):
    def __init__(self, fail_status: bool = False, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.status_calls: list[str] = []
        self._fail_status = fail_status

    def api_call(self, method: str, json: dict[str, Any]) -> dict[str, Any]:
        if self._fail_status:
            raise SlackClientError("invalid_arguments")
        assert method == "agents.sessions.setStatus"
        self.status_calls.append(json["status"])
        return {"ok": True}


def _pill_and_card(client: StatusClient) -> StatusWithCardProgressSink:
    return StatusWithCardProgressSink(
        lambda: SlackAgentStatusProgressSink(client, "C1", "1.0"),
        lambda: FallbackProgressSink(
            lambda: SlackTaskCardProgressSink(client, "C1", "1.0"),
            lambda: SlackProgressSink(client, "C1", "1.0"),
        ),
    )


class TestStatusWithCardProgressSink:
    def test_pill_and_card_are_open_together_and_both_come_down_on_close(self) -> None:
        client = StatusClient()
        sink = _pill_and_card(client)
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        assert client.status_calls == ["processing"]
        assert _card_of(client.posted[0])["type"] == "task_card"
        assert _card_of(client.updated[-1])["title"] == "파일 읽는 중"
        sink.close()
        assert client.status_calls == ["processing", "active"]
        assert client.deleted == []
        card = _card_of(client.updated[-1])
        assert card["status"] == "complete"
        assert card["title"] == DONE_TITLE
        assert _bullets(card) == [START_TEXT, "파일 읽는 중"]

    def test_failed_pill_leaves_the_card_running(self) -> None:
        client = StatusClient(fail_status=True)
        sink = _pill_and_card(client)
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        assert _card_of(client.updated[-1])["title"] == "파일 읽는 중"
        sink.close()
        assert client.deleted == []
        assert _card_of(client.updated[-1])["status"] == "complete"

    def test_failed_request_leaves_the_card_as_error_with_its_steps(self) -> None:
        client = StatusClient()
        sink = _pill_and_card(client)
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        sink.fail()
        sink.close()
        card = _card_of(client.updated[-1])
        assert card["status"] == "error"
        assert card["title"] == FAILED_TITLE
        assert _bullets(card) == [START_TEXT, "파일 읽는 중"]
        assert client.deleted == []

    def test_plain_fallback_lines_are_still_deleted_on_close(self) -> None:
        client = StatusClient(fail_blocks=True)
        sink = _pill_and_card(client)
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        sink.fail()
        sink.close()
        assert client.deleted == [{"channel": "C1", "ts": "111.222"}]

    def test_pill_without_a_thread_is_skipped_and_card_still_opens(self) -> None:
        client = StatusClient()
        sink = StatusWithCardProgressSink(
            lambda: SlackAgentStatusProgressSink(client, "D1", ""),
            lambda: SlackTaskCardProgressSink(client, "D1", ""),
        )
        sink.open(START_TEXT)
        assert client.status_calls == []
        assert len(client.posted) == 1

    def test_rejected_card_falls_back_to_plain_lines_beside_the_pill(self) -> None:
        client = StatusClient(fail_blocks=True)
        sink = _pill_and_card(client)
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        assert client.status_calls == ["processing"]
        assert "blocks" not in client.posted[-1]
        assert client.updated[-1]["text"] == f"{START_TEXT}\n파일 읽는 중"


def _streaming(
    client: FakeClient, channel: str = "C1", team_id: str = "T_TEAM", user_id: str = "U_ASK",
) -> FallbackProgressSink:
    return FallbackProgressSink(
        lambda: SlackStreamingProgressSink(
            client, channel, "1.0",
            team_id=team_id, user_id=user_id, bot_display_name="이카리 신지",
        ),
        lambda: SlackProgressSink(client, channel, "1.0", "이카리 신지"),
    )


class TestSlackStreamingProgressSink:
    def test_adds_only_new_lines_to_started_thread(self) -> None:
        client = FakeClient()
        sink = SlackStreamingProgressSink(
            client, "C1", "1.0", team_id="T_TEAM", user_id="U_ASK",
            bot_display_name="이카리 신지",
        )
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        sink.append(["명령 실행 중"])
        assert client.started[0]["thread_ts"] == "1.0"
        assert client.started[0]["markdown_text"] == START_TEXT
        assert [call["markdown_text"] for call in client.appended] == [
            "\n파일 읽는 중", "\n명령 실행 중",
        ]

    def test_dm_does_not_stream(self) -> None:
        # chat.startStream requires thread_ts, and a DM has no thread to reply in.
        with pytest.raises(ProgressStreamUnavailable):
            SlackStreamingProgressSink(
                FakeClient(), "D1", "1.0", team_id="T_TEAM", user_id="U_ASK",
            )

    def test_when_finished_closes_the_stream_and_clears_the_display_mark(self) -> None:
        client = FakeClient()
        sink = SlackStreamingProgressSink(client, "C1", "1.0", team_id="T_TEAM", user_id="U_ASK")
        sink.open(START_TEXT)
        sink.close()
        assert client.stopped == [{"channel": "C1", "ts": "333.444"}]
        assert client.deleted == [{"channel": "C1", "ts": "333.444"}]

    def test_if_could_not_open_neither_appends_nor_closes(self) -> None:
        client = FakeClient()
        sink = SlackStreamingProgressSink(client, "C1", "1.0", team_id="T_TEAM", user_id="U_ASK")
        sink.append([IDLE_TEXT])
        sink.close()
        assert client.appended == [] and client.stopped == [] and client.deleted == []


class TestFallbackProgressSink:
    def test_does_not_use_rewrite_when_streaming_works(self) -> None:
        client = FakeClient()
        sink = _streaming(client)
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        assert len(client.started) == 1
        assert client.posted == [] and client.updated == []

    def test_start_rejected_opens_with_rewrite(self) -> None:
        client = FakeClient(fail_stream="start")
        sink = _streaming(client)
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        assert client.started == []
        assert client.posted[0]["text"] == START_TEXT
        assert client.updated[-1]["text"] == f"{START_TEXT}\n파일 읽는 중"

    def test_if_rejected_midway_it_re_emits_the_lines_viewed_so_far_as_is(self) -> None:
        client = FakeClient(fail_stream="append")
        sink = _streaming(client)
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        # The failed stream is closed and the rewrite sink reopens with everything so far.
        assert client.stopped == [{"channel": "C1", "ts": "333.444"}]
        assert client.posted[0]["text"] == f"{START_TEXT}\n파일 읽는 중"

    def test_after_switching_streaming_is_not_attempted_again(self) -> None:
        client = FakeClient(fail_stream="append")
        sink = _streaming(client)
        sink.open(START_TEXT)
        sink.append(["파일 읽는 중"])
        sink.append(["명령 실행 중"])
        # A request that will be rejected must not be retried on every tick.
        assert client.appended == []
        assert client.updated[-1]["text"] == f"{START_TEXT}\n파일 읽는 중\n명령 실행 중"

    def test_dm_opens_in_rewrite_mode_from_the_start(self) -> None:
        client = FakeClient()
        sink = _streaming(client, channel="D1")
        sink.open(START_TEXT)
        assert client.started == []
        assert client.posted[0]["text"] == START_TEXT

    def test_when_finished_closes_the_display_mark_in_use(self) -> None:
        client = FakeClient()
        sink = _streaming(client)
        sink.open(START_TEXT)
        sink.close()
        assert client.deleted == [{"channel": "C1", "ts": "333.444"}]

    def test_sends_recipient_team_and_user_together(self) -> None:
        # Slack rejects the call with missing_recipient_* unless both are sent.
        client = FakeClient()
        sink = _streaming(client)
        sink.open(START_TEXT)
        assert client.started[0]["recipient_team_id"] == "T_TEAM"
        assert client.started[0]["recipient_user_id"] == "U_ASK"

    def test_does_not_send_request_when_recipient_unknown_and_opens_with_rewrite(self) -> None:
        # Identity lookup has not finished yet; do not send a call that will be rejected.
        client = FakeClient()
        sink = _streaming(client, team_id="")
        sink.open(START_TEXT)
        assert client.started == []
        assert client.posted[0]["text"] == START_TEXT


class _StatusClient:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.fail = fail

    def api_call(self, method: str, json: dict) -> dict:
        self.calls.append((method, json))
        if self.fail:
            raise SlackClientError("invalid_arguments")
        return {"ok": True}


def test_agent_status_sink_turns_status_on_and_off_without_posting() -> None:
    from slack_cli_agent.slack.progress import SlackAgentStatusProgressSink

    client = _StatusClient()
    sink = SlackAgentStatusProgressSink(client, "C1", "111.1")
    sink.open("확인하는 중")
    sink.append(["파일 읽는 중"])
    sink.close()
    sink.close()
    assert [c[1]["status"] for c in client.calls] == ["processing", "active"]
    assert all(c[0] == "agents.sessions.setStatus" for c in client.calls)
    assert client.calls[0][1] == {"channel_id": "C1", "thread_ts": "111.1", "status": "processing"}


def test_agent_status_sink_needs_thread() -> None:
    from slack_cli_agent.slack.progress import SlackAgentStatusProgressSink

    with pytest.raises(ProgressStreamUnavailable):
        SlackAgentStatusProgressSink(_StatusClient(), "D1", "")


def test_agent_status_rejected_falls_back() -> None:
    from slack_cli_agent.slack.progress import SlackAgentStatusProgressSink

    backup = FakeSink()
    sink = FallbackProgressSink(
        lambda: SlackAgentStatusProgressSink(_StatusClient(fail=True), "C1", "111.1"),
        lambda: backup,
    )
    sink.open("확인하는 중")
    sink.append(["파일 읽는 중"])
    sink.close()
    assert backup.opened == ["확인하는 중"]
    assert backup.lines == ["파일 읽는 중"]
    assert backup.closed == 1


def test_agent_status_logs_success_and_failure(caplog: pytest.LogCaptureFixture) -> None:
    from slack_cli_agent.slack.progress import SlackAgentStatusProgressSink

    caplog.set_level(logging.INFO, logger="slack_cli_agent.slack.progress")
    sink = SlackAgentStatusProgressSink(_StatusClient(), "C1", "111.1")
    sink.open("확인하는 중")
    sink.close()
    assert "에이전트 상태 설정 : status=processing C1:111.1" in caplog.text
    assert "에이전트 상태 설정 : status=active C1:111.1" in caplog.text

    caplog.clear()
    failing = SlackAgentStatusProgressSink(_StatusClient(fail=True), "C1", "111.1")
    with pytest.raises(SlackClientError):
        failing.open("확인하는 중")
    assert "에이전트 상태 설정 실패 : status=processing C1:111.1 invalid_arguments" in caplog.text


class SlowOpenSink(FakeSink):
    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()
        self.events: list[str] = []

    def open(self, text: str) -> None:
        self.release.wait(5.0)
        self.events.append("open")
        super().open(text)

    def close(self) -> None:
        self.events.append("close")
        super().close()


class TestProgressOpenOffTheCallerThread:
    def _session(self, sink: Any, log_path: Path) -> ProgressSession:
        settings = RuntimeSettings(progress_tick_sec=0.01, progress_idle_sec=1000)
        return ProgressSession(ProgressTracker(settings), sink, log_path, 0.01)

    def test_start_returns_while_the_sink_open_is_still_pending(self, tmp_path: Path) -> None:
        sink = SlowOpenSink()
        session = self._session(sink, tmp_path / "s.log")
        started = time.monotonic()
        session.start()
        assert time.monotonic() - started < 1.0
        assert sink.opened == []
        sink.release.set()
        session.stop()
        assert sink.events == ["open", "close"]

    def test_a_stop_before_the_open_finishes_still_closes_once_after_it(self, tmp_path: Path) -> None:
        sink = SlowOpenSink()
        session = self._session(sink, tmp_path / "s.log")
        session.start()
        threading.Timer(0.1, sink.release.set).start()
        session.stop()
        deadline = time.time() + 2.0
        while sink.closed < 1 and time.time() < deadline:
            time.sleep(0.01)
        assert sink.events == ["open", "close"]
        assert sink.closed == 1
