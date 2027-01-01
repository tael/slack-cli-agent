"""The SDK-driven claude turn: option selection, argv and env, and the process lifecycle."""

from __future__ import annotations

import dataclasses
import importlib
import json
import os
import sys
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from fake_exec import write_fake

from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.audit_warm import WARM_RAW_KEY
from slack_cli_agent.engine.base import EngineRequest
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.claude_sdk import SdkTransport, sdk_argv, sdk_env
from slack_cli_agent.engine.runner import EngineRunner
from slack_cli_agent.engine.stream_json import StreamJsonRun, StreamJsonTransport
from slack_cli_agent.engine.tool_selection import ToolSelection
from slack_cli_agent.engine.turn_cancel import TurnCancel, holding_cancel

FORMAT = ["--output-format", "stream-json", "--verbose"]

#: The CLI's side of the SDK connection: answers initialize, then waits for the prompt.
HANDSHAKE = """
import json, sys
asked = json.loads(sys.stdin.readline())
assert asked["request"]["subtype"] == "initialize"
print(json.dumps({"type": "control_response", "response": {
    "subtype": "success", "request_id": asked["request_id"], "response": {"commands": []}}}), flush=True)
PROMPT = json.loads(sys.stdin.readline())["message"]["content"]
"""

SCRIPT_OK = """
import json, os, sys
def emit(event):
    print(json.dumps(event), flush=True)
emit({"type": "system", "subtype": "init", "session_id": "s", "apiKeySource": "none"})
emit({"type": "assistant", "message": {"role": "assistant", "model": "m",
                                       "content": [{"type": "text", "text": "draft"}]}})
emit({"type": "result", "subtype": "success", "is_error": False, "session_id": "s", "num_turns": 1,
      "duration_ms": 5, "duration_api_ms": 4, "usage": {"input_tokens": 1},
      "result": "entry=" + os.environ.get("CLAUDE_CODE_ENTRYPOINT", "") + " home=" + os.environ.get("HOME", "-")
                + " prompt=" + PROMPT + " args=" + " ".join(sys.argv[1:])})
"""

SCRIPT_UNTYPED_EVENT = """
import json
print(json.dumps({"type": "system", "subtype": "init", "session_id": "s"}), flush=True)
print(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": []}}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "s",
                  "result": "still answered", "usage": {"input_tokens": 1}}), flush=True)
"""

SCRIPT_429 = """
import json
print(json.dumps({"type": "system", "subtype": "init", "session_id": "s"}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "session_id": "s",
                  "result": "API Error: 429 rate limit", "usage": {"input_tokens": 0}}), flush=True)
"""

SCRIPT_USAGE_LIMIT = """
import json
print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "session_id": "s",
                  "api_error_status": 429, "result": "You've hit your session limit",
                  "usage": {"input_tokens": 0}}), flush=True)
"""

SCRIPT_NO_RESULT = """
import json
print(json.dumps({"type": "system", "subtype": "init", "session_id": "s"}), flush=True)
"""

SCRIPT_HANGS = """
import json, time
print(json.dumps({"type": "system", "subtype": "init", "session_id": "s"}), flush=True)
time.sleep(60)
"""


SCRIPT_REFUSES_TO_START = """
import sys
sys.stderr.write("No conversation found")
sys.exit(3)
"""

SCRIPT_NEVER_CONNECTS = """
import time
time.sleep(60)
"""


def _cmd(tmp_path: Path, script: str, handshake: str = HANDSHAKE) -> list[str]:
    body = tmp_path / "fake_cli.py"
    body.write_text(handshake + script, encoding="utf-8")
    binary = write_fake(tmp_path / "claude", f'exec {sys.executable} {body} "$@"\n')
    return [str(binary), "-p", *FORMAT, "--", "hello"]


def _engine(tmp_path: Path, options: dict[str, object]) -> ClaudeEngine:
    profile = Profile.from_dict({
        "name": "sdktest",
        "primary_engine": {"type": "claude", "binary": "claude", "model": "claude-opus-5", "options": options},
        "state_dir": str(tmp_path / "state"),
    })
    return ClaudeEngine(profile, RuntimeSettings())


def _request(workdir: Path, *, interactive_session: bool = False) -> EngineRequest:
    return EngineRequest(
        prompt="hello", system_prompt="system", session_id="11111111-1111-1111-1111-111111111111",
        resume=False, model="claude-opus-5", effort="medium", workdir=workdir,
        tools=ToolSelection.allow(["Read"]), trust_level=TrustLevel.GENERAL, request_id="req-1",
        interactive_session=interactive_session,
    )


def _run(
    engine: ClaudeEngine, script: str, tmp_path: Path, timeout: float = 30.0, handshake: str = HANDSHAKE, **kw,
):
    transport = SdkTransport(engine.result_is_final)
    env = kw.pop("env", {"PATH": "/usr/bin:/bin"})
    done = transport.run(_cmd(tmp_path, script, handshake), str(tmp_path), timeout, env, **kw)
    return engine.parse(done.stdout, done.stderr, done.returncode), done


@pytest.fixture(scope="module", autouse=True)
def _bridge_imported() -> None:
    """Import the bridge and what the SDK itself imports on connect, so no test pays for it in its call phase."""
    for name in (
        "slack_cli_agent.engine.claude_sdk_bridge", "claude_agent_sdk._internal.query",
        "claude_agent_sdk._internal.session_resume", "claude_agent_sdk._internal.session_store_validation",
        "claude_agent_sdk._internal.transport.subprocess_cli", "claude_agent_sdk._internal.message_parser",
    ):
        importlib.import_module(name)


@pytest.fixture
def engine(tmp_path: Path) -> ClaudeEngine:
    return _engine(tmp_path, {"sdk": True})


@pytest.mark.slow
def test_a_turn_through_the_sdk_parses_like_a_plain_stream(
    engine: ClaudeEngine, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    response, done = _run(engine, SCRIPT_OK, tmp_path)

    assert response.ok
    assert "entry=sdk-py" in response.body
    assert "prompt=hello" in response.body
    assert response.body.endswith("args=" + " ".join([*FORMAT, "--input-format", "stream-json"]))
    assert "claude-agent-sdk" not in caplog.text
    assert "home=-" in response.body
    assert [json.loads(line)["type"] for line in done.stdout.splitlines()] == ["system", "assistant", "result"]


def test_a_429_result_is_parsed_as_the_error_it_is(engine: ClaudeEngine, tmp_path: Path) -> None:
    response, _ = _run(engine, SCRIPT_429, tmp_path)

    assert not response.ok
    assert "429" in "".join(str(v) for v in response.raw.values())


@pytest.mark.parametrize("exit_code", [0, 1])
def test_a_usage_limit_is_detected_for_the_account_rotation(
    engine: ClaudeEngine, tmp_path: Path, exit_code: int,
) -> None:
    response, _ = _run(engine, f"{SCRIPT_USAGE_LIMIT}\nraise SystemExit({exit_code})\n", tmp_path)

    limit = engine.detect_usage_limit(response)
    assert limit is not None
    assert limit.source == "status_code"


def test_an_event_the_sdk_cannot_type_does_not_lose_the_answer(engine: ClaudeEngine, tmp_path: Path) -> None:
    response, _ = _run(engine, SCRIPT_UNTYPED_EVENT, tmp_path)

    assert response.ok
    assert response.body == "still answered"


def test_a_process_that_ends_without_a_result_returns(engine: ClaudeEngine, tmp_path: Path) -> None:
    _, done = _run(engine, SCRIPT_NO_RESULT, tmp_path)

    assert done.returncode == 0
    assert "init" in done.stdout


def test_a_process_that_refuses_to_start_returns_its_exit_code_and_error(
    engine: ClaudeEngine, tmp_path: Path,
) -> None:
    response, done = _run(engine, SCRIPT_REFUSES_TO_START, tmp_path, handshake="")

    assert not response.ok
    assert done.returncode == 3
    assert "No conversation found" in done.stderr


@pytest.mark.slow
def test_a_process_that_never_connects_is_ended_at_the_deadline(engine: ClaudeEngine, tmp_path: Path) -> None:
    with pytest.raises(Exception, match="timed out") as raised:
        _run(engine, SCRIPT_NEVER_CONNECTS, tmp_path, timeout=1.0, handshake="")

    assert type(raised.value).__name__ == "TimeoutExpired"


def test_only_the_turn_deadline_limits_a_slow_connection(
    engine: ClaudeEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    query = importlib.import_module("claude_agent_sdk._internal.query").Query
    original = query.__init__
    limits: list[float] = []

    def spy(self: object, *args: Any, **kw: Any) -> None:
        limits.append(kw["initialize_timeout"])
        original(self, *args, **kw)

    monkeypatch.setattr(query, "__init__", spy)

    response, _ = _run(engine, SCRIPT_OK, tmp_path, timeout=3600.0)

    assert response.ok
    assert len(limits) == 1
    assert limits[0] > 3600.0


def test_a_prompt_larger_than_the_pipe_arrives_whole(engine: ClaudeEngine, tmp_path: Path) -> None:
    script = """
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "s",
                  "result": "length " + str(len(PROMPT)), "usage": {"input_tokens": 1}}), flush=True)
"""
    cmd = [*_cmd(tmp_path, script)[:-1], "가" * 300_000]

    done = SdkTransport(engine.result_is_final).run(cmd, str(tmp_path), 30.0, {"PATH": "/usr/bin:/bin"})

    assert engine.parse(done.stdout, done.stderr, done.returncode).body == "length 300000"


def test_control_lines_are_dropped_and_events_that_mention_them_are_kept() -> None:
    bridge = importlib.import_module("slack_cli_agent.engine.claude_sdk_bridge")
    kept = json.dumps({"type": "assistant", "text": '"control_response"'}) + "\n"
    dropped = json.dumps({"type": "control_response", "response": {}}) + "\n"

    assert bridge.without_control_lines(dropped + kept) == kept


def test_no_session_thread_outlives_the_turn(engine: ClaudeEngine, tmp_path: Path) -> None:
    _run(engine, SCRIPT_OK, tmp_path)

    mine = [t for t in threading.enumerate() if t.name in {"sdk-session", "sdk-output-end"}]
    for thread in mine:
        thread.join(10)
    assert [t for t in mine if t.is_alive()] == []


def test_progress_lines_still_reach_the_engine_callback(engine: ClaudeEngine, tmp_path: Path) -> None:
    seen: list[str] = []

    _run(engine, SCRIPT_OK, tmp_path, on_stdout_line=seen.append)

    assert len(seen) == 3


def test_the_sdk_argv_drops_the_print_flag_and_the_prompt() -> None:
    cmd = ["claude", "-p", *FORMAT, "--append-system-prompt", "-p", "--", "prompt"]

    assert sdk_argv(cmd) == [
        "claude", *FORMAT, "--append-system-prompt", "-p", "--input-format", "stream-json",
    ]
    with pytest.raises(ValueError, match="stream-json"):
        sdk_argv(["claude", "-p", "--output-format", "json", "--", "prompt"])
    with pytest.raises(ValueError, match="-p"):
        sdk_argv(["claude", *FORMAT, "--", "prompt"])


def test_the_env_is_exactly_the_engine_env_plus_the_marker() -> None:
    assert sdk_env({"PATH": "/x", "HOME": "/h"}) == {"PATH": "/x", "HOME": "/h", "CLAUDE_CODE_ENTRYPOINT": "sdk-py"}
    assert sdk_env(None) == {"CLAUDE_CODE_ENTRYPOINT": "sdk-py"}


def test_the_spawned_process_gets_that_env_and_no_inherited_one(
    engine: ClaudeEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    class SpyRun(StreamJsonRun):
        def __init__(
            self, cmd: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None, *rest: Any, **kw: Any,
        ) -> None:
            seen["env"] = dict(env or {})
            seen["argv"] = cmd
            super().__init__(cmd, cwd, timeout, env, *rest, **kw)

    monkeypatch.setattr("slack_cli_agent.engine.claude_sdk_bridge.StreamJsonRun", SpyRun)
    monkeypatch.setenv("SDK_LEAK_PROBE", "leaked")
    cmd = _cmd(tmp_path, SCRIPT_OK)

    SdkTransport(engine.result_is_final).run(cmd, str(tmp_path), 30.0, {"PATH": "/usr/bin:/bin", "A": "1"})

    assert seen["env"] == {"PATH": "/usr/bin:/bin", "A": "1", "CLAUDE_CODE_ENTRYPOINT": "sdk-py"}
    assert seen["argv"] == sdk_argv(cmd)


@pytest.mark.slow
def test_a_turn_past_its_deadline_raises_timeout_expired(engine: ClaudeEngine, tmp_path: Path) -> None:
    with pytest.raises(Exception, match="timed out") as raised:
        _run(engine, SCRIPT_HANGS, tmp_path, timeout=1.0)

    assert type(raised.value).__name__ == "TimeoutExpired"


def _kill_on_init(cancel: TurnCancel, stoppers: list[threading.Thread]) -> Callable[[str], None]:
    def on_line(line: str) -> None:
        if '"init"' in line:
            stopper = threading.Thread(target=cancel.cancel)
            stoppers.append(stopper)
            stopper.start()

    return on_line


def test_a_stop_during_the_turn_ends_the_process(engine: ClaudeEngine, tmp_path: Path) -> None:
    cancel = TurnCancel()
    stoppers: list[threading.Thread] = []
    with holding_cancel(cancel):
        _, done = _run(engine, SCRIPT_HANGS, tmp_path, on_stdout_line=_kill_on_init(cancel, stoppers))
    for stopper in stoppers:
        stopper.join()

    assert done.returncode != 0


def test_a_stop_that_landed_before_the_spawn_kills_it_at_once(engine: ClaudeEngine, tmp_path: Path) -> None:
    cancel = TurnCancel()
    cancel.cancel()
    with holding_cancel(cancel):
        _, done = _run(engine, SCRIPT_HANGS, tmp_path)

    assert done.returncode != 0


def test_a_missing_sdk_runs_the_turn_as_plain_stream_json(
    engine: ClaudeEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    def refuse(name: str) -> object:
        raise ImportError(name)

    monkeypatch.setattr("slack_cli_agent.engine.claude_sdk.importlib.import_module", refuse)

    with caplog.at_level("WARNING"):
        response, _ = _run(engine, SCRIPT_OK, tmp_path, handshake="PROMPT = 'argv'")

    assert response.ok
    assert "claude-agent-sdk" in caplog.text


def _argv(engine: ClaudeEngine, tmp_path: Path) -> list[str]:
    return engine.build_command(_request(tmp_path))


def test_the_transport_priority_is_interactive_then_sdk_then_stream_json(tmp_path: Path) -> None:
    both = _engine(tmp_path, {"sdk": True, "stream_json": True})
    stream_only = _engine(tmp_path, {"sdk": False, "stream_json": True})
    interactive = _engine(tmp_path, {"sdk": True, "stream_json": True, "dm_session": "interactive"})

    assert isinstance(both.transport_for(_request(tmp_path)), SdkTransport)
    assert isinstance(stream_only.transport_for(_request(tmp_path)), StreamJsonTransport)
    assert interactive.transport_for(_request(tmp_path, interactive_session=True)) is not None
    assert not isinstance(interactive.transport_for(_request(tmp_path, interactive_session=True)), SdkTransport)


def test_the_sdk_turn_follows_the_prewarm_option(tmp_path: Path) -> None:
    on = _engine(tmp_path, {"sdk": True, "stream_json": True, "prewarm": True})
    off = _engine(tmp_path, {"sdk": True, "stream_json": True})
    sdk_only_off = _engine(tmp_path, {"sdk": True})

    assert on.can_warm(_request(tmp_path)) is True
    assert on.warm_block_reason(_request(tmp_path)) == ""
    assert off.can_warm(_request(tmp_path)) is False
    assert off.warm_block_reason(_request(tmp_path)) == "prewarm_off"
    assert sdk_only_off.warm_block_reason(_request(tmp_path)) == "prewarm_off"


WARM_FAKE = r'''
import json, os, sys
args = sys.argv[1:]
streamed = "--input-format" in args
if streamed:
    line = json.loads(sys.stdin.readline())
    if line["type"] == "control_request":
        print(json.dumps({"type": "control_response", "response": {
            "subtype": "success", "request_id": line["request_id"], "response": {}}}), flush=True)
        line = json.loads(sys.stdin.readline())
    prompt = line["message"]["content"]
else:
    prompt = args[-1]
print(json.dumps({"type": "system", "subtype": "init", "session_id": "s"}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "s", "num_turns": 1,
                  "duration_ms": 5, "duration_api_ms": 4, "usage": {"input_tokens": 1},
                  "result": "entry=" + os.environ.get("CLAUDE_CODE_ENTRYPOINT", "") + " print=" + str("-p" in args)
                  + " prompt=" + prompt}), flush=True)
if streamed:
    sys.stdin.read()
'''


@pytest.fixture
def warm_rig(tmp_path: Path):
    script = tmp_path / "fake_claude.py"
    script.write_text(WARM_FAKE, encoding="utf-8")
    binary = write_fake(tmp_path / "claude", f'exec {sys.executable} {script} "$@"\n')
    profile = Profile.from_dict({
        "name": "sdkwarm",
        "primary_engine": {
            "type": "claude", "binary": str(binary), "model": "claude-opus-5",
            "options": {"sdk": True, "stream_json": True, "prewarm": True},
        },
        "state_dir": str(tmp_path / "state"),
    })
    settings = RuntimeSettings()
    engine = ClaudeEngine(profile, settings)
    runner = EngineRunner(settings, source_env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)})
    workdir = tmp_path / "work"
    workdir.mkdir()
    return engine, runner, workdir


def test_a_warm_sdk_turn_is_a_hit_on_an_sdk_session(warm_rig) -> None:
    engine, runner, workdir = warm_rig

    runner.warm_up(engine, _request(workdir))
    response = runner.run(engine, dataclasses.replace(_request(workdir), prompt="question"))

    assert response.ok
    assert response.raw[WARM_RAW_KEY] == {"hit": True, "miss": ""}
    assert response.body == "entry=sdk-py print=False prompt=question"


def test_a_warm_turn_without_the_package_still_runs(warm_rig, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, runner, workdir = warm_rig

    def refuse(name: str) -> object:
        raise ImportError(name)

    monkeypatch.setattr("slack_cli_agent.engine.claude_sdk.importlib.import_module", refuse)

    runner.warm_up(engine, _request(workdir))
    response = runner.run(engine, dataclasses.replace(_request(workdir), prompt="question"))

    assert response.ok
    assert response.raw[WARM_RAW_KEY] == {"hit": True, "miss": ""}
    assert "prompt=question" in response.body


def test_an_unclaimed_warm_session_ends_with_its_process(warm_rig) -> None:
    engine, runner, workdir = warm_rig
    before = set(threading.enumerate())
    runner.warm_up(engine, _request(workdir))
    started = [t for t in threading.enumerate() if t not in before and t.name == "sdk-session"]
    assert len(started) == 1

    runner.cancel_warm("req-1")
    started[0].join(10)

    assert not started[0].is_alive()


def test_a_warm_mismatch_runs_the_sdk_transport_with_the_marker(
    warm_rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, runner, workdir = warm_rig
    seen: dict[str, Mapping[str, str]] = {}

    class SpyRun(StreamJsonRun):
        def __init__(
            self, cmd: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None, *rest: Any, **kw: Any,
        ) -> None:
            seen["env"] = dict(env or {})
            seen["argv"] = {"cmd": " ".join(cmd)}
            super().__init__(cmd, cwd, timeout, env, *rest, **kw)

    monkeypatch.setattr("slack_cli_agent.engine.claude_sdk_bridge.StreamJsonRun", SpyRun)

    runner.warm_up(engine, _request(workdir))
    other = dataclasses.replace(_request(workdir), prompt="question", system_prompt="another system")
    response = runner.run(engine, other)

    assert response.ok
    assert response.raw[WARM_RAW_KEY]["hit"] is False
    assert response.raw[WARM_RAW_KEY]["miss"].startswith("mismatch_")
    assert "entry=sdk-py print=False" in response.body
    assert "another system" in seen["argv"]["cmd"]
    assert seen["env"]["CLAUDE_CODE_ENTRYPOINT"] == "sdk-py"


def test_the_sdk_option_asks_for_the_same_argv_as_stream_json(tmp_path: Path) -> None:
    sdk = _argv(_engine(tmp_path, {"sdk": True}), tmp_path)

    assert sdk == _argv(_engine(tmp_path, {"sdk": False, "stream_json": True}), tmp_path)


@pytest.mark.parametrize("options", [{}, {"sdk": True}, {"sdk": None}, {"sdk": "false"}])
def test_a_turn_runs_on_the_sdk_unless_the_profile_opts_out(tmp_path: Path, options: dict[str, object]) -> None:
    assert isinstance(_engine(tmp_path, options).transport_for(_request(tmp_path)), SdkTransport)


def test_the_opt_out_runs_the_print_command(tmp_path: Path) -> None:
    engine = _engine(tmp_path, {"sdk": False})
    argv = _argv(engine, tmp_path)

    at = argv.index("--output-format")
    assert argv[at : at + 2] == ["--output-format", "json"]
    assert engine.transport_for(_request(tmp_path)) is None
    assert engine.warm_block_reason(_request(tmp_path)) == "stream_json_off"
