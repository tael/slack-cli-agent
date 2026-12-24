"""The helper claude calls: which way they run, and that the SDK way gives the callers what `claude -p` did."""

from __future__ import annotations

import importlib
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from fake_exec import write_fake

from slack_cli_agent.core import fast_ack
from slack_cli_agent.core.oneshot_claude import OneShotClaude
from slack_cli_agent.engine.claude_sdk import call_argv
from slack_cli_agent.engine.claude_sdk_call import as_printed
from slack_cli_agent.guard import asked_check, claude_call, finish_review, plan_start
from slack_cli_agent.guard.claude_call import SDK_CALLS_ENV, export_sdk_calls, run_claude, sdk_process, start_claude
from slack_cli_agent.guard.figurative import ModelFigurativeCorrector
from slack_cli_agent.reliability import patch_notes

#: Refuses the print flag, answers the SDK connection, then answers the prompt as ANSWER_MODE says.
FAKE = """
import json, os, sys, time
if "-p" in sys.argv or "--print" in sys.argv:
    sys.exit(9)
asked = json.loads(sys.stdin.readline())
print(json.dumps({"type": "control_response", "response": {
    "subtype": "success", "request_id": asked["request_id"], "response": {"commands": []}}}), flush=True)
prompt = json.loads(sys.stdin.readline())["message"]["content"]
mode = os.environ.get("ANSWER_MODE", "")
if mode == "hang":
    open(os.environ["READY"], "w").close()
    time.sleep(60)
answer = os.environ.get("ANSWER") or "echo:" + prompt
event = {"type": "result", "subtype": "success", "is_error": mode == "error", "result": answer, "session_id": "s",
         "duration_ms": 1, "duration_api_ms": 1, "num_turns": 1}
if "--json-schema" in sys.argv:
    event["structured_output"] = json.loads(answer)
print(json.dumps(event), flush=True)
"""


@pytest.fixture(scope="module", autouse=True)
def _sdk_imported() -> None:
    """Import what the first SDK call imports, so no test pays for it in its call phase."""
    for name in (
        claude_call.SDK_CALL_MODULE, "claude_agent_sdk._internal.query", "claude_agent_sdk._internal.session_resume",
        "claude_agent_sdk._internal.session_store_validation",
        "claude_agent_sdk._internal.transport.subprocess_cli", "claude_agent_sdk._internal.message_parser",
    ):
        importlib.import_module(name)


@pytest.fixture
def claude(tmp_path: Path) -> str:
    body = tmp_path / "fake.py"
    body.write_text(FAKE, encoding="utf-8")
    return str(write_fake(tmp_path / "claude", f'exec {sys.executable} {body} "$@"\n'))


@pytest.fixture
def env(tmp_path: Path, claude: str) -> dict[str, str]:
    return {"PATH": f"{tmp_path}:/usr/bin:/bin", SDK_CALLS_ENV: "1", "READY": str(tmp_path / "ready")}


def test_the_switch_is_set_and_an_inherited_one_removed() -> None:
    env = {"A": "b"}
    export_sdk_calls(True, env)
    assert env == {"A": "b", SDK_CALLS_ENV: "1"} and sdk_process(env) is not None
    export_sdk_calls(False, env)
    assert env == {"A": "b"} and sdk_process(env) is None


def test_without_the_switch_the_print_command_runs_as_given(tmp_path: Path) -> None:
    exe = str(write_fake(tmp_path / "claude", 'echo "$@"; cat\n'))
    done = run_claude([exe, "-p", "--model", "haiku"], input_text="hi", timeout=10, env={"PATH": "/usr/bin:/bin"})
    assert (done.returncode, done.stdout) == (0, "-p --model haiku\nhi")


def test_without_the_package_the_print_command_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str],
) -> None:
    def refuse(name: str) -> object:
        raise ImportError(name)

    monkeypatch.setattr(importlib, "import_module", refuse)
    exe = str(write_fake(tmp_path / "plain", 'echo "$1"\n'))
    assert run_claude([exe, "-p"], input_text="", timeout=10, env=env).stdout == "-p\n"


def test_the_argv_loses_the_print_flag_and_keeps_every_other_value() -> None:
    argv, wanted = call_argv(["/x/claude", "-p", "--tools", "", "--output-format", "json", "--json-schema", "{}"])
    assert wanted == "json" and argv == [
        "/x/claude", "--tools", "", "--json-schema", "{}",
        "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
    ]
    assert call_argv(["claude", "-p"])[1] == "text"
    assert call_argv(["claude", "-p", "--output-format", "stream-json", "--verbose"])[0].count("--verbose") == 1
    with pytest.raises(ValueError, match="보조 호출"):
        call_argv(["claude", "--model", "haiku"])


def test_a_stream_without_a_result_is_a_failed_empty_call() -> None:
    only_init = '{"type": "system", "subtype": "init"}\n'
    assert as_printed(only_init, "json") == ("", True) and as_printed("", "text") == ("", True)
    assert as_printed(only_init, "stream-json") == (only_init, True)


@pytest.mark.parametrize("wanted", ["text", "json", "stream-json"])
def test_each_format_is_what_the_print_mode_writes(claude: str, env: dict[str, str], wanted: str) -> None:
    done = run_claude([claude, "-p", "--output-format", wanted], input_text="질문", timeout=10, env=env)
    assert done.returncode == 0
    if wanted == "text":
        assert done.stdout == "echo:질문\n"
    else:
        assert json.loads(done.stdout)["result"] == "echo:질문" and "control_response" not in done.stdout


def test_an_error_result_exits_nonzero(claude: str, env: dict[str, str]) -> None:
    done = run_claude([claude, "-p"], input_text="x", timeout=10, env={**env, "ANSWER_MODE": "error"})
    assert done.returncode == 1 and done.stdout == "echo:x\n"


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return True
    return False


def test_a_call_past_its_limit_raises_with_the_process_gone(claude: str, env: dict[str, str]) -> None:
    process = start_claude([claude, "-p"], env={**env, "ANSWER_MODE": "hang"}, timeout=0.4)
    with pytest.raises(Exception, match="timed out") as raised:
        process.communicate("x")
    assert type(raised.value).__name__ == "TimeoutExpired"
    assert _gone(process.pid) and process.communicate() == ("", "")


def _one_shot(claude: str, env: dict[str, str], **kw: Any) -> OneShotClaude:
    return OneShotClaude("p", model="haiku", env=env, timeout_sec=kw.pop("timeout_sec", 10), executable=claude, **kw)


def test_one_shot_result_and_timeout(claude: str, env: dict[str, str]) -> None:
    done = _one_shot(claude, {**env, "ANSWER": '{"a": 1}'}, json_schema={"type": "object"}).run()
    assert done.returncode == 0 and json.loads(done.stdout)["structured_output"] == {"a": 1}
    late = _one_shot(claude, {**env, "ANSWER_MODE": "hang"}, timeout_sec=0.4).run()
    assert late.timed_out and late.returncode is None


def test_one_shot_kill_ends_a_running_session(claude: str, env: dict[str, str], tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "ready")
    call = _one_shot(claude, {**env, "ANSWER_MODE": "hang"})
    box: list[Any] = []
    thread = threading.Thread(target=lambda: box.append(call.run()))
    thread.start()
    # Opening a FIFO blocks until the fake CLI has the prompt and opens its end.
    (tmp_path / "ready").open().close()
    call.kill()
    thread.join(5)
    assert box and box[0].cancelled and not box[0].timed_out


@pytest.mark.parametrize(
    ("mode", "limit", "kind"), [("", 10.0, "ok"), ("error", 10.0, "error"), ("hang", 0.4, "timeout")],
)
def test_fast_ack_process(claude: str, env: dict[str, str], tmp_path: Path, mode: str, limit: float, kind: str) -> None:
    process = fast_ack.start_haiku(
        fast_ack.haiku_command(claude), {**env, "ANSWER": "확인할게요", "ANSWER_MODE": mode}, tmp_path, limit,
    )
    assert isinstance(process, fast_ack.SdkHaikuProcess)
    process.send("질문")
    answer = process.result()
    process.close()
    assert answer.kind == kind and answer.text == ("확인할게요" if kind == "ok" else "")


def test_a_fast_ack_session_closed_without_a_prompt_is_ended(claude: str, env: dict[str, str], tmp_path: Path) -> None:
    process = fast_ack.start_haiku(fast_ack.haiku_command(claude), env, tmp_path, 10.0)
    assert isinstance(process, fast_ack.SdkHaikuProcess)
    process.close()
    assert process._process.wait(5) is None and _gone(process._process.pid)


def test_the_judges_read_the_sdk_answer(claude: str, env: dict[str, str]) -> None:
    verifier = finish_review.ModelClaimVerifier(executable=claude, env={**env, "ANSWER": '{"unsupported": []}'})
    assert verifier("답", "근거") == [] and verifier.status == "ok"
    row = {"what": "x", "verdict": finish_review.VERDICT_MET, "basis": "b"}
    checks = finish_review.PlanCheckJudge(executable=claude, env={**env, "ANSWER": json.dumps({"results": [row]})})
    assert checks([{"what": "x"}], "답", "근거") and checks.status == "ok"
    asked = asked_check.AskedJudge(
        executable=claude, env={**env, "ANSWER": '{"results": [{"n": 1, "value": "v", "asked": false}]}'},
    )
    assert asked("질문", ["문장"]) == [] and asked.status == "ok"


def test_the_corrector_reads_the_sdk_answer(claude: str, env: dict[str, str]) -> None:
    corrector = ModelFigurativeCorrector(executable=claude, env={**env, "ANSWER": '{"fixes": []}'})
    assert corrector("문장", work=True) == {"fixes": []}


def test_planner_and_patch_notes_take_the_switch_from_their_own_environment(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key, value in {**env, "ANSWER": '{"type": "short"}'}.items():
        monkeypatch.setenv(key, value)
    planned = claude_call.result_event(plan_start._call_claude("p", "haiku", 10, {}).stdout)
    assert planned is not None and planned["structured_output"] == {"type": "short"}
    assert patch_notes.run_model("p", 10) == '{"type": "short"}\n'
