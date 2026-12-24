"""An engine process started before its prompt, and what the runner does with it."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest
from fake_exec import write_fake

from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import EngineRequest
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.runner import EngineRunner
from slack_cli_agent.engine.stream_json import LIVE_PROCESSES, StreamJsonRun
from slack_cli_agent.engine.tool_selection import ToolSelection
from slack_cli_agent.engine.warm import MISS_NOTES_LIMIT, WARM_TURNS, WarmRegistry, warm_block_reason

FAKE_BODY = r'''
import json, os, sys, time
log = "@LOG@"
args = sys.argv[1:]
streamed = "--input-format" in args
open(log, "a").write(json.dumps({"pid": os.getpid(), "streamed": streamed, "args": args}) + "\n")
if streamed:
    prompt = json.loads(sys.stdin.readline())["message"]["content"]
else:
    prompt = args[-1]
open(log, "a").write(json.dumps({"prompt": prompt}) + "\n")
print(json.dumps({"type": "system", "subtype": "init", "session_id": "s"}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "답: " + prompt,
                  "session_id": "s", "num_turns": 1, "duration_ms": 5, "usage": {"input_tokens": 1}}), flush=True)
if streamed:
    sys.stdin.read()
time.sleep(0)
'''


@pytest.fixture
def rig(tmp_path: Path):
    script = tmp_path / "fake_claude.py"
    log = tmp_path / "calls.jsonl"
    script.write_text(FAKE_BODY.replace("@LOG@", str(log)), encoding="utf-8")
    binary = write_fake(tmp_path / "claude", f'exec {sys.executable} {script} "$@"\n')
    profile = Profile.from_dict({
        "name": "warmtest",
        "primary_engine": {
            "type": "claude", "binary": str(binary), "model": "claude-opus-5",
            "options": {"sdk": False, "stream_json": True, "prewarm": True},
        },
        "state_dir": str(tmp_path / "state"),
    })
    settings = RuntimeSettings()
    engine = ClaudeEngine(profile, settings)
    runner = EngineRunner(settings, source_env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)})
    workdir = tmp_path / "work"
    workdir.mkdir()
    return engine, runner, workdir, log


def _request(workdir: Path, **overrides: object) -> EngineRequest:
    base: dict[str, object] = {
        "prompt": "", "system_prompt": "시스템 지침", "session_id": "11111111-1111-1111-1111-111111111111",
        "resume": False, "model": "claude-opus-5", "effort": "medium", "workdir": workdir,
        "tools": ToolSelection.allow(["Read"]), "trust_level": TrustLevel.GENERAL, "request_id": "req-1",
    }
    base.update(overrides)
    return EngineRequest(**base)  # type: ignore[arg-type]


def _calls(log: Path) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def _wait_started(log: Path, count: int = 1) -> None:
    end = time.monotonic() + 15
    while len([c for c in _calls(log) if "pid" in c]) < count and time.monotonic() < end:
        time.sleep(0.02)
    assert len([c for c in _calls(log) if "pid" in c]) >= count


def _wait_gone(pid: int) -> None:
    end = time.monotonic() + 15
    while _alive(pid) and time.monotonic() < end:
        time.sleep(0.02)
    assert not _alive(pid)


def _wait_idle() -> None:
    end = time.monotonic() + 15
    while LIVE_PROCESSES.count() and time.monotonic() < end:
        time.sleep(0.05)
    assert LIVE_PROCESSES.count() == 0


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_matching_early_start_receives_the_prompt_on_stdin(rig) -> None:
    engine, runner, workdir, log = rig
    runner.warm_up(engine, _request(workdir))
    _wait_started(log)
    assert [c["streamed"] for c in _calls(log) if "streamed" in c] == [True]

    response = runner.run(engine, _request(workdir, prompt="질문입니다"))

    assert response.ok
    assert response.body == "답: 질문입니다"
    started = [c for c in _calls(log) if "streamed" in c]
    assert len(started) == 1
    assert "질문입니다" not in started[0]["args"]
    assert "--input-format" in started[0]["args"]
    _wait_idle()


def test_a_different_system_prompt_discards_the_early_start_and_runs_the_usual_way(rig) -> None:
    engine, runner, workdir, log = rig
    runner.warm_up(engine, _request(workdir))
    _wait_started(log)
    early_pid = next(c["pid"] for c in _calls(log) if "pid" in c)

    response = runner.run(engine, _request(workdir, prompt="질문", system_prompt="다른 지침"))

    assert response.ok
    started = [c for c in _calls(log) if "streamed" in c]
    assert [c["streamed"] for c in started] == [True, False]
    assert started[1]["args"][-1] == "질문"
    _wait_gone(early_pid)
    _wait_idle()


def test_cancelling_ends_the_early_process(rig) -> None:
    engine, runner, workdir, log = rig
    runner.warm_up(engine, _request(workdir))
    _wait_started(log)
    pid = next(c["pid"] for c in _calls(log) if "pid" in c)
    assert _alive(pid)

    runner.cancel_warm("req-1")

    _wait_gone(pid)
    assert WARM_TURNS.take("req-1") is None
    _wait_idle()


def test_a_request_the_engine_cannot_warm_starts_nothing(rig, tmp_path: Path) -> None:
    _engine, runner, workdir, log = rig
    off = ClaudeEngine(
        Profile.from_dict({
            "name": "warmtest",
            "primary_engine": {"type": "claude", "binary": "claude", "model": "claude-opus-5",
                               "options": {"sdk": False, "stream_json": True}},
            "state_dir": str(tmp_path / "state"),
        }),
        RuntimeSettings(),
    )

    runner.warm_up(off, _request(workdir))

    assert _calls(log) == []
    assert WARM_TURNS.take("req-1") is None


def test_the_early_start_is_taken_once(rig) -> None:
    engine, runner, workdir, log = rig
    runner.warm_up(engine, _request(workdir))
    _wait_started(log)
    runner.run(engine, _request(workdir, prompt="하나"))
    runner.run(engine, _request(workdir, prompt="둘"))

    started = [c for c in _calls(log) if "streamed" in c]
    assert [c["streamed"] for c in started] == [True, False]
    _wait_idle()


@pytest.mark.parametrize("failure", [BrokenPipeError("closed"), ValueError("write to closed file")])
def test_a_prompt_that_cannot_be_delivered_runs_the_usual_way(rig, monkeypatch, failure) -> None:
    engine, runner, workdir, log = rig
    runner.warm_up(engine, _request(workdir))
    _wait_started(log)
    early_pid = next(c["pid"] for c in _calls(log) if "pid" in c)

    def refuse(self, text: str) -> None:
        raise failure

    monkeypatch.setattr(StreamJsonRun, "send", refuse)

    response = runner.run(engine, _request(workdir, prompt="질문"))

    assert response.ok
    assert response.body == "답: 질문"
    started = [c for c in _calls(log) if "streamed" in c]
    assert [c["streamed"] for c in started] == [True, False]
    _wait_gone(early_pid)
    _wait_idle()


def test_an_early_start_for_another_workdir_is_discarded(rig, tmp_path: Path) -> None:
    engine, runner, workdir, log = rig
    other = tmp_path / "other"
    other.mkdir()
    runner.warm_up(engine, _request(workdir))
    _wait_started(log)

    response = runner.run(engine, _request(other, prompt="질문"))

    assert response.ok
    assert [c["streamed"] for c in _calls(log) if "streamed" in c] == [True, False]
    _wait_idle()


def test_an_early_start_with_another_time_limit_is_discarded(rig) -> None:
    engine, runner, workdir, log = rig
    runner.warm_up(engine, _request(workdir), timeout_sec=1234.0)
    _wait_started(log)

    response = runner.run(engine, _request(workdir, prompt="질문"))

    assert response.ok
    assert [c["streamed"] for c in _calls(log) if "streamed" in c] == [True, False]
    _wait_idle()


def _outcome(response) -> dict:
    return response.raw["warm"]


def test_a_taken_early_start_is_recorded_as_a_hit(rig) -> None:
    engine, runner, workdir, log = rig
    runner.warm_up(engine, _request(workdir))
    _wait_started(log)

    response = runner.run(engine, _request(workdir, prompt="질문"))

    assert _outcome(response) == {"hit": True, "miss": ""}
    _wait_idle()


def test_a_request_nothing_was_prepared_for_is_a_miss_with_that_reason(rig) -> None:
    engine, runner, workdir, _log = rig

    response = runner.run(engine, _request(workdir, prompt="질문", request_id="req-none"))

    assert _outcome(response) == {"hit": False, "miss": "none_prepared"}


def test_a_second_run_of_the_same_request_is_a_miss_because_the_first_consumed_it(rig) -> None:
    engine, runner, workdir, log = rig
    runner.warm_up(engine, _request(workdir, request_id="req-twice"))
    _wait_started(log)

    first = runner.run(engine, _request(workdir, prompt="하나", request_id="req-twice"))
    second = runner.run(engine, _request(workdir, prompt="둘", request_id="req-twice"))

    assert _outcome(first)["hit"] is True
    assert _outcome(second) == {"hit": False, "miss": "consumed"}
    _wait_idle()


def test_a_different_system_prompt_is_a_miss_naming_the_argv(rig) -> None:
    engine, runner, workdir, log = rig
    runner.warm_up(engine, _request(workdir))
    _wait_started(log)

    response = runner.run(engine, _request(workdir, prompt="질문", system_prompt="다른 지침"))

    assert _outcome(response) == {"hit": False, "miss": "mismatch_argv"}
    _wait_idle()


def test_an_undeliverable_prompt_is_a_miss_naming_the_write(rig, monkeypatch) -> None:
    engine, runner, workdir, log = rig
    runner.warm_up(engine, _request(workdir))
    _wait_started(log)

    def refuse(self, text: str) -> None:
        raise BrokenPipeError("closed")

    monkeypatch.setattr(StreamJsonRun, "send", refuse)

    response = runner.run(engine, _request(workdir, prompt="질문"))

    assert _outcome(response) == {"hit": False, "miss": "write_failed"}
    _wait_idle()


def test_an_engine_with_prewarm_off_leaves_that_reason_for_the_run(tmp_path: Path) -> None:
    profile = Profile.from_dict({
        "name": "warmtest",
        "primary_engine": {"type": "claude", "binary": "claude", "model": "claude-opus-5",
                           "options": {"sdk": False, "stream_json": True}},
        "state_dir": str(tmp_path / "state"),
    })
    engine = ClaudeEngine(profile, RuntimeSettings())
    request = _request(tmp_path, request_id="req-off")

    assert engine.warm_block_reason(request) == "prewarm_off"
    WARM_TURNS.note_miss("req-off", warm_block_reason(engine, request))
    assert WARM_TURNS.miss_reason("req-off") == "prewarm_off"
    assert WARM_TURNS.miss_reason("req-off") == "none_prepared"


@pytest.mark.parametrize(("options", "interactive", "reason"), [
    ({"prewarm": True}, False, "stream_json_off"),
    ({"stream_json": True, "prewarm": True, "dm_session": "interactive"}, True, "interactive"),
    ({"stream_json": True, "prewarm": True}, True, ""),
])
def test_the_claude_engine_names_why_it_cannot_warm(tmp_path: Path, options, interactive, reason) -> None:
    profile = Profile.from_dict({
        "name": "warmtest",
        "primary_engine": {"type": "claude", "binary": "claude", "model": "claude-opus-5",
                           "options": {"sdk": False, **options}},
        "state_dir": str(tmp_path / "state"),
    })
    engine = ClaudeEngine(profile, RuntimeSettings())

    assert engine.warm_block_reason(_request(tmp_path, interactive_session=interactive)) == reason
    assert engine.can_warm(_request(tmp_path, interactive_session=interactive)) is (reason == "")


def test_the_miss_notes_stay_bounded() -> None:
    registry = WarmRegistry()
    for index in range(MISS_NOTES_LIMIT + 10):
        registry.note_miss(f"r{index}", "x")

    assert registry.miss_reason("r0") == "none_prepared"
    assert registry.miss_reason(f"r{MISS_NOTES_LIMIT + 9}") == "x"
