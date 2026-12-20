"""Hook shim, completion rule, transcript delta and result JSON of interactive turns, on real recordings."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_engine import claude_profile
from test_engine_capability import SETTINGS

from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.claude_interactive import argv, completion, stop_shim
from slack_cli_agent.engine.claude_interactive.completion import (
    NS_PER_S,
    decide_completion,
    load_events,
)
from slack_cli_agent.engine.claude_interactive.result_json import build_result, render_result
from slack_cli_agent.engine.claude_interactive.transcript_delta import (
    compute_delta,
    transcript_size,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "claude_interactive"
SESSION_ID = "87e7c00a-5784-4c49-a90d-39f878ad8157"
TRANSCRIPT = FIXTURES / "transcripts" / f"{SESSION_ID}.jsonl"


def turn_dir_from(run: str, tmp_path: Path) -> Path:
    """Copies a recorded run under the names stop_shim writes: <event>-<ns>.json."""
    target = tmp_path / run
    target.mkdir()
    for source in (FIXTURES / "hooks" / run).glob("hook-*.json"):
        shutil.copy(source, target / source.name.removeprefix("hook-"))
    return target


def last_stamp(events: list[completion.HookEvent], name: str) -> int:
    return max(e.stamp_ns for e in events if e.name == name)


def after(events: list[completion.HookEvent], seconds: float, name: str = "Stop") -> int:
    return last_stamp(events, name) + int(seconds * NS_PER_S)


class TestStopShim:
    def payload(self, **extra: object) -> str:
        return json.dumps({"hook_event_name": "Stop", "session_id": "s", **extra})

    def test_writes_event_named_file_and_nothing_to_stdout(self, tmp_path: Path, capsys) -> None:
        stdin = io.StringIO(self.payload(last_assistant_message="안녕"))
        assert stop_shim.main(["shim", str(tmp_path / "turn")], stdin) == 0
        assert capsys.readouterr().out == ""
        (written,) = (tmp_path / "turn").glob("Stop-*.json")
        assert json.loads(written.read_text(encoding="utf-8"))["last_assistant_message"] == "안녕"

    def test_same_stamp_does_not_overwrite(self, tmp_path: Path) -> None:
        first = stop_shim.record(tmp_path, self.payload(n=1), stamp_ns=5)
        second = stop_shim.record(tmp_path, self.payload(n=2), stamp_ns=5)
        assert first != second
        assert len(list(tmp_path.glob("Stop-*.json"))) == 2

    def test_concurrent_hooks_never_share_a_file(self, tmp_path: Path) -> None:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(8) as pool:
            paths = list(pool.map(lambda n: stop_shim.record(tmp_path, self.payload(n=n), stamp_ns=7), range(24)))
        assert len(set(paths)) == 24
        assert len(list(tmp_path.glob("Stop-*.json"))) == 24
        assert not list(tmp_path.glob(".*"))
        contents = sorted(json.loads(p.read_text(encoding="utf-8"))["n"] for p in tmp_path.glob("Stop-*.json"))
        assert contents == list(range(24))

    @pytest.mark.parametrize("raw", ["", "not json", "[1]", "null"])
    def test_bad_input_exits_zero_and_writes_nothing(self, tmp_path: Path, raw: str) -> None:
        assert stop_shim.main(["shim", str(tmp_path)], io.StringIO(raw)) == 0
        assert list(tmp_path.iterdir()) == []

    def test_unwritable_turn_dir_still_exits_zero(self, tmp_path: Path) -> None:
        blocker = tmp_path / "file"
        blocker.write_text("x")
        assert stop_shim.main(["shim", str(blocker / "turn")], io.StringIO(self.payload())) == 0

    def test_runs_as_module_entry_point(self, tmp_path: Path) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "slack_cli_agent.engine.claude_interactive.stop_shim", str(tmp_path)],
            input=self.payload(), capture_output=True, text=True, check=False,
        )
        assert (proc.returncode, proc.stdout) == (0, "")
        assert len(list(tmp_path.glob("Stop-*.json"))) == 1

    def test_unsafe_event_name_cannot_escape_turn_dir(self, tmp_path: Path) -> None:
        raw = json.dumps({"hook_event_name": "../../evil"})
        stop_shim.record(tmp_path / "turn", raw)
        assert [p.name.split("-")[0] for p in (tmp_path / "turn").iterdir()] == ["Unknown"]


class TestCompletionWithTeammates:
    def test_first_stop_with_idle_teammates_is_not_final_until_settled(self, tmp_path: Path) -> None:
        events = load_events(turn_dir_from("A-teams", tmp_path))
        stops = [e for e in events if e.name == "Stop"]
        assert len(stops) == 3
        before_final = stops[1].stamp_ns + int(0.5 * NS_PER_S)
        assert decide_completion(events[: events.index(stops[1]) + 1], now_ns=before_final) is None

    def test_completes_on_final_stop_after_settle(self, tmp_path: Path) -> None:
        events = [e for e in load_events(turn_dir_from("A-teams", tmp_path)) if e.name != "SessionEnd"]
        assert decide_completion(events, now_ns=after(events, 1.0)) is None
        done = decide_completion(events, now_ns=after(events, 3.5))
        assert done is not None
        assert done.reason == completion.REASON_TEAMMATES_IDLE
        assert done.last_assistant_message == "DONE ALPHA BETA\n\n[[RECIPIENT:ASKER]]"
        assert done.prompt_id == "f936019d-f0f0-46e7-ab92-6d523d0b3e87"
        assert (done.teammate_count, done.stop_count) == (2, 3)

    def test_session_end_completes_at_once(self, tmp_path: Path) -> None:
        events = load_events(turn_dir_from("A-teams", tmp_path))
        done = decide_completion(events, now_ns=after(events, 0.0, "SessionEnd"))
        assert done is not None and done.reason == completion.REASON_SESSION_END

    def test_without_session_end_background_running_is_ignored(self, tmp_path: Path) -> None:
        events = [e for e in load_events(turn_dir_from("A-teams", tmp_path)) if e.name != "SessionEnd"]
        done = decide_completion(events, now_ns=after(events, 3.5))
        assert done is not None
        assert done.reason == completion.REASON_TEAMMATES_IDLE

    def test_teammate_never_idle_waits_for_quiet_period(self, tmp_path: Path) -> None:
        events = [
            e for e in load_events(turn_dir_from("A-teams", tmp_path))
            if e.name not in {"SessionEnd", "TeammateIdle", "SubagentStop"}
        ]
        assert decide_completion(events, now_ns=after(events, 19)) is None
        done = decide_completion(events, now_ns=after(events, 20.5))
        assert done is not None and done.reason == completion.REASON_QUIET

    def test_cap_ends_turn_without_any_stop(self, tmp_path: Path) -> None:
        events = [
            e for e in load_events(turn_dir_from("A-teams", tmp_path))
            if e.name in {"UserPromptSubmit", "PreToolUse"}
        ]
        start = events[0].stamp_ns
        assert decide_completion(events, now_ns=start + 100 * NS_PER_S, cap_s=300) is None
        done = decide_completion(events, now_ns=start + 301 * NS_PER_S, cap_s=300)
        assert done is not None
        assert (done.reason, done.last_assistant_message, done.is_error) == ("cap", None, False)


class TestCompletionWithoutTeammates:
    def test_blocked_stop_waits_for_the_continuation(self, tmp_path: Path) -> None:
        events = load_events(turn_dir_from("B-teams-ci", tmp_path))
        events = [e for e in events if e.name != "SessionEnd"]
        first_stop = next(e for e in events if e.name == "Stop")
        only_first = [e for e in events if e.stamp_ns <= first_stop.stamp_ns]
        assert decide_completion(only_first, now_ns=first_stop.stamp_ns + NS_PER_S) is None

    def test_continuation_stop_completes_at_once_and_records_the_block(self, tmp_path: Path) -> None:
        events = load_events(turn_dir_from("B-teams-ci", tmp_path))
        done = decide_completion(events, now_ns=last_stamp(events, "Stop"))
        assert done is not None
        assert done.stop_hook_active is True
        assert done.stop_count == 2
        assert (done.last_assistant_message or "").startswith("teammate 를 띄울 도구가")

    def test_plain_stop_completes_after_grace(self, tmp_path: Path) -> None:
        events = [e for e in load_events(turn_dir_from("D-resume", tmp_path)) if e.name != "SessionEnd"]
        first = events[:2]
        assert [e.name for e in first] == ["UserPromptSubmit", "Stop"]
        assert decide_completion(first, now_ns=first[1].stamp_ns + NS_PER_S) is None
        done = decide_completion(first, now_ns=first[1].stamp_ns + 3 * NS_PER_S)
        assert done is not None and done.reason == completion.REASON_STOP
        assert done.stop_hook_active is False

    def test_no_prompt_submit_means_not_started(self) -> None:
        events = [completion.HookEvent("Stop", 1, {"stop_hook_active": False})]
        assert decide_completion(events, now_ns=10**15) is None

    def test_stop_failure_completes_as_error(self) -> None:
        events = [
            completion.HookEvent("UserPromptSubmit", 1, {"prompt_id": "p", "session_id": "s"}),
            completion.HookEvent("StopFailure", 2, {"prompt_id": "p", "session_id": "s", "error": "rate_limit"}),
        ]
        done = decide_completion(events, now_ns=3)
        assert done is not None
        assert (done.reason, done.is_error, done.error_text) == ("stop_failure", True, "rate_limit")


class TestTranscriptDelta:
    def test_delta_counts_each_message_once(self) -> None:
        delta = compute_delta(TRANSCRIPT, 0)
        assert delta.num_turns == 9
        assert delta.usage == {
            "input_tokens": 22, "output_tokens": 2869,
            "cache_creation_input_tokens": 156376, "cache_read_input_tokens": 376252,
        }
        assert delta.model == "claude-opus-5-5"

    def test_offset_excludes_earlier_rows(self, tmp_path: Path) -> None:
        copy = tmp_path / "s.jsonl"
        lines = TRANSCRIPT.read_text().splitlines(keepends=True)
        copy.write_text("".join(lines))
        offset = transcript_size(copy)
        with copy.open("a") as handle:
            handle.write(json.dumps({"type": "assistant", "message": {
                "id": "m_new", "model": "claude-sonnet-5-5",
                "usage": {"input_tokens": 3, "output_tokens": 5,
                          "cache_creation_input_tokens": 7, "cache_read_input_tokens": 11}}}) + "\n")
        delta = compute_delta(copy, offset)
        assert delta.num_turns == 1
        assert delta.usage == {"input_tokens": 3, "output_tokens": 5,
                               "cache_creation_input_tokens": 7, "cache_read_input_tokens": 11}
        assert delta.model == "claude-sonnet-5-5"

    def test_model_usage_is_session_cumulative_and_includes_subagent_files(self) -> None:
        delta = compute_delta(TRANSCRIPT, transcript_size(TRANSCRIPT))
        assert delta.num_turns == 0
        assert delta.usage == dict.fromkeys(delta.usage, 0)
        assert delta.model_usage == {
            "claude-opus-5-5": {"inputTokens": 18, "outputTokens": 1942,
                                "cacheCreationInputTokens": 85909, "cacheReadInputTokens": 307597},
            "claude-haiku-5-5": {"inputTokens": 4, "outputTokens": 927,
                                 "cacheCreationInputTokens": 70467, "cacheReadInputTokens": 68655},
            "claude-sonnet-5-5": {"inputTokens": 8, "outputTokens": 168,
                                  "cacheCreationInputTokens": 19699, "cacheReadInputTokens": 40547},
        }

    def test_missing_transcript_is_empty_not_an_error(self, tmp_path: Path) -> None:
        delta = compute_delta(tmp_path / "none.jsonl", 0)
        assert (delta.num_turns, delta.model, delta.model_usage) == (0, None, {})


class TestResultJsonThroughRealParse:
    @pytest.fixture
    def engine(self, tmp_path: Path) -> ClaudeEngine:
        return ClaudeEngine(claude_profile(tmp_path), SETTINGS)

    def test_success_object_is_accepted_unchanged(self, engine: ClaudeEngine, tmp_path: Path) -> None:
        events = load_events(turn_dir_from("A-teams", tmp_path))
        done = decide_completion(events, now_ns=after(events, 0.0, "SessionEnd"))
        assert done is not None
        delta = compute_delta(TRANSCRIPT, 0)
        stdout = render_result(done, delta, session_id=SESSION_ID, duration_ms=45000)
        response = engine.parse(stdout, "", 0)
        assert response.ok
        assert response.body == "DONE ALPHA BETA\n\n[[RECIPIENT:ASKER]]"
        assert response.session_id == SESSION_ID
        assert response.turns == delta.num_turns
        assert response.elapsed == 45.0
        assert response.usage is not None
        assert response.usage.output_tokens == delta.usage["output_tokens"]
        assert response.usage.cache_read_tokens == delta.usage["cache_read_input_tokens"]
        assert response.usage.unavailable == frozenset()
        assert response.model_usage is not None
        assert response.model_usage["claude-opus-5-5"].cost_usd is None
        opus = response.model_usage["claude-opus-5-5"]
        assert opus.output_tokens == delta.model_usage["claude-opus-5-5"]["outputTokens"]
        assert response.model_actual == "claude-opus-5-5"

    def test_empty_final_text_is_reported_as_error(self, engine: ClaudeEngine, tmp_path: Path) -> None:
        events = [
            completion.HookEvent("UserPromptSubmit", 1, {"prompt_id": "p", "session_id": "s"}),
        ]
        done = decide_completion(events, now_ns=10 * NS_PER_S, cap_s=1)
        assert done is not None
        obj = build_result(done, compute_delta(tmp_path / "n.jsonl", 0), session_id="s", duration_ms=1)
        assert (obj["type"], obj["is_error"], obj["subtype"]) == ("result", True, "error_during_execution")
        assert not engine.parse(json.dumps(obj), "", 0).ok

    def test_stop_failure_carries_error_text(self, engine: ClaudeEngine, tmp_path: Path) -> None:
        events = [
            completion.HookEvent("UserPromptSubmit", 1, {"prompt_id": "p", "session_id": "s"}),
            completion.HookEvent("StopFailure", 2, {"prompt_id": "p", "session_id": "s", "error": "server_error"}),
        ]
        done = decide_completion(events, now_ns=3)
        assert done is not None
        obj = build_result(done, compute_delta(tmp_path / "n.jsonl", 0), session_id=None, duration_ms=1)
        assert obj["result"] == "server_error"
        assert obj["session_id"] == "s"
        assert obj["is_error"] is True


TEAM2 = FIXTURES / "transcripts" / "84f463cd-team2-intermediate-stop.jsonl"


class TestLeadMustAnswerTeammatesBeforeCompletion:
    """final-on-dm-team2 (12-16): the lead's Stop at 09:33:53.97 came before it read the
    idle notifications delivered at 53.976; its real answer was written at about 57.1.
    Hook events are reconstructed from the transcript row times (the run's hook dir is gone)."""

    def events(self, tmp_path: Path, *, with_final_stop: bool) -> list[completion.HookEvent]:
        transcript = TEAM2
        if not with_final_stop:  # what was on disk when the intermediate Stop was judged
            transcript = tmp_path / "before.jsonl"
            rows = TEAM2.read_text(encoding="utf-8").splitlines()
            transcript.write_text("\n".join(rows[:-1]) + "\n", encoding="utf-8")
        def at(second: float) -> int:
            return int(second * NS_PER_S)

        stop = {"transcript_path": str(transcript), "prompt_id": "p", "stop_hook_active": False}
        def spawn(name: str) -> dict[str, object]:
            return {"tool_name": "Agent", "tool_input": {"name": name, "subagent_type": "handoff"}, "prompt_id": "p"}
        events = [
            completion.HookEvent("UserPromptSubmit", at(0), {"prompt_id": "p"}),
            completion.HookEvent("PreToolUse", at(48.8), spawn("alpha")),
            completion.HookEvent("PreToolUse", at(50.1), spawn("beta")),
            completion.HookEvent("TeammateIdle", at(52.8), {"teammate_name": "alpha", "prompt_id": "p"}),
            completion.HookEvent("TeammateIdle", at(53.8), {"teammate_name": "beta", "prompt_id": "p"}),
            completion.HookEvent("Stop", at(53.97), {**stop, "last_assistant_message": "중간 안내"}),
        ]
        if with_final_stop:
            events.append(completion.HookEvent("Stop", at(57.1), {**stop, "last_assistant_message": "DONE ALPHA BETA"}))
        return events

    def test_intermediate_stop_is_not_final_even_after_settle(self, tmp_path: Path) -> None:
        events = self.events(tmp_path, with_final_stop=False)
        assert decide_completion(events, now_ns=int(57.0 * NS_PER_S)) is None

    def test_intermediate_stop_falls_back_to_quiet_period(self, tmp_path: Path) -> None:
        events = self.events(tmp_path, with_final_stop=False)
        done = decide_completion(events, now_ns=int(75.0 * NS_PER_S))
        assert done is not None and done.reason == completion.REASON_QUIET

    def test_final_stop_after_teammate_messages_completes(self, tmp_path: Path) -> None:
        events = self.events(tmp_path, with_final_stop=True)
        done = decide_completion(events, now_ns=int(60.5 * NS_PER_S))
        assert done is not None
        assert done.reason == completion.REASON_TEAMMATES_IDLE
        assert done.last_assistant_message == "DONE ALPHA BETA"

    def test_unreadable_transcript_leaves_hooks_alone(self) -> None:
        assert completion.lead_answered_teammates("/nonexistent/x.jsonl", {"alpha"}) is None


class TestTeamHintInArgv:
    def test_hint_appended_to_system_prompt_only_on_interactive(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.claude_interactive import argv

        cmd = ["claude", "-p", "--output-format", "stream-json", "--settings", "{}",
               "--append-system-prompt", "지침", "--", "안녕"]
        out = argv.to_interactive_argv(cmd, tmp_path, "python3")
        value = out[out.index("--append-system-prompt") + 1]
        assert value == f"지침\n{argv.TEAM_HINT}" and "name" in argv.TEAM_HINT
        assert cmd[cmd.index("--append-system-prompt") + 1] == "지침"
        assert out[-2:] == ["--", "안녕"]


def test_add_dir_pairs_move_into_settings_so_the_tui_asks_nothing(tmp_path) -> None:
    cmd = ["claude", "-p", "--output-format", "json", "--add-dir", "/tmp/a", "--add-dir", "/tmp/b",
           "--settings", json.dumps({"permissions": {"additionalDirectories": ["/tmp/a"]}}), "--", "--add-dir"]
    out = argv.to_interactive_argv(cmd, tmp_path, "python3")

    assert "--add-dir" not in out[:-2]
    assert "/tmp/b" not in out
    settings = json.loads(out[out.index("--settings") + 1])
    assert settings["permissions"]["additionalDirectories"] == ["/tmp/a", "/tmp/b"]
    assert out[-2:] == ["--", "--add-dir"]


def test_without_add_dir_the_settings_gain_no_permissions(tmp_path) -> None:
    cmd = ["claude", "-p", "--output-format", "json", "--settings", "{}", "--", "x"]
    out = argv.to_interactive_argv(cmd, tmp_path, "python3")

    assert "permissions" not in json.loads(out[out.index("--settings") + 1])


def test_settings_with_a_non_list_directories_value_fall_back_to_print(tmp_path) -> None:
    cmd = ["claude", "-p", "--output-format", "json", "--add-dir", "/tmp/a", "--settings",
           json.dumps({"permissions": {"additionalDirectories": "x"}}), "--", "x"]
    with pytest.raises(argv.InteractiveArgvError):
        argv.to_interactive_argv(cmd, tmp_path, "python3")
