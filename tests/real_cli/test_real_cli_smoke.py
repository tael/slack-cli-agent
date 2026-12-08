from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import Engine, EngineRequest
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.environment import create_environment_policy
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.runner import EngineRunner
from slack_cli_agent.engine.tool_selection import ToolSelection

pytestmark = pytest.mark.real_cli

QUESTION = "2 더하기 3은? 숫자만 답하라"
ANSWER = "5"

ENGINES: list[dict[str, Any]] = [
    {"id": "claude", "cls": ClaudeEngine, "type": "claude",
     "binary": "claude", "model": "claude-opus-5", "effort": "low"},
    {"id": "codex", "cls": CodexEngine, "type": "codex",
     "binary": "codex", "model": "gpt-5.6-luna", "effort": "low",
     "options": {"sandbox": "read-only", "network": False}},
    {"id": "gemini", "cls": GeminiEngine, "type": "gemini",
     "binary": "agy", "model": "gemini-3.8-flash", "effort": "low"},
]


def _build(spec: dict[str, Any], tmp_path: Path, env: dict[str, str]) -> tuple[Engine, EngineRunner]:
    binary = shutil.which(spec["binary"])
    if binary is None:
        pytest.skip(f"{spec['binary']} 가 설치돼 있지 않다")
    engine_block: dict[str, Any] = {
        "type": spec["type"], "binary": binary, "model": spec["model"],
    }
    if spec.get("options"):
        engine_block["options"] = spec["options"]
    profile = Profile.from_dict({
        "name": f"smoke-{spec['id']}",
        "primary_engine": engine_block,
        "state_dir": str(tmp_path / "state"),
        "work_root": str(tmp_path / "work"),
    })
    settings = RuntimeSettings(request_timeout_sec=180)
    policy = create_environment_policy(spec["type"], profile.name, None)
    runner = EngineRunner(settings, environment_policy=policy, source_env=env)
    return spec["cls"](profile, settings), runner


def _request(spec: dict[str, Any], engine: Engine, workdir: Path, **over: Any) -> EngineRequest:
    base: dict[str, Any] = {
        "prompt": QUESTION,
        "system_prompt": "질문에 짧게 답한다.",
        "session_id": engine.new_session_id(),
        "resume": False,
        "model": spec["model"],
        "effort": spec["effort"],
        "workdir": workdir,
        "readable_dirs": (),
        "tools": ToolSelection.allow(["Read"]),
        "trust_level": TrustLevel.OWNER,
    }
    base.update(over)
    return EngineRequest(**base)


def _params() -> list[Any]:
    return [pytest.param(s, id=s["id"]) for s in ENGINES]


@pytest.mark.parametrize("spec", _params())
def test_answers_a_one_sentence_question(
    spec: dict[str, Any], tmp_path: Path, real_env: dict[str, str],
) -> None:
    engine, runner = _build(spec, tmp_path, real_env)
    workdir = tmp_path / "work"
    workdir.mkdir(parents=True, exist_ok=True)

    try:
        response = runner.run(engine, _request(spec, engine, workdir))
    except subprocess.SubprocessError as exc:
        pytest.fail(f"{spec['id']} 실행 자체가 실패했다: {exc}")

    if not response.ok and "로그인" in response.body:
        pytest.skip(f"{spec['id']} 가 로그인돼 있지 않다")
    assert response.ok, f"{spec['id']} 실패: {response.failure_reason} / {response.body[:200]}"
    assert ANSWER in response.body


@pytest.mark.parametrize("spec", _params())
def test_resumed_session_knows_earlier_conversation(
    spec: dict[str, Any], tmp_path: Path, real_env: dict[str, str],
) -> None:
    engine, runner = _build(spec, tmp_path, real_env)
    workdir = tmp_path / "work"
    workdir.mkdir(parents=True, exist_ok=True)

    first = runner.run(engine, _request(
        spec, engine, workdir, prompt="내가 고른 숫자는 741이다. 알겠다고만 답하라",
    ))
    if not first.ok and "로그인" in first.body:
        pytest.skip(f"{spec['id']} 가 로그인돼 있지 않다")
    assert first.ok, f"{spec['id']} 첫 턴 실패: {first.failure_reason} / {first.body[:200]}"

    # Who issues the session id differs per engine: codex and gemini CLIs issue it, claude takes ours.
    session_id = engine.session_id_from(first) or first.session_id
    assert session_id, f"{spec['id']} 가 재개용 세션 식별자를 안 냈다"

    second = runner.run(engine, _request(
        spec, engine, workdir, resume=True, session_id=session_id,
        prompt="내가 고른 숫자가 뭐였지? 숫자만 답하라",
    ))
    assert second.ok, f"{spec['id']} 재개 실패: {second.failure_reason} / {second.body[:200]}"
    assert "741" in second.body


@pytest.mark.parametrize("spec", _params())
def test_words_starting_with_a_hyphen_also_go_as_the_prompt(
    spec: dict[str, Any], tmp_path: Path, real_env: dict[str, str],
) -> None:
    """A user message starting with '-h' or '--help' is read by the CLI as a flag.
    claude is guarded with the `--` separator, the others by argument position.
    """
    engine, runner = _build(spec, tmp_path, real_env)
    workdir = tmp_path / "work"
    workdir.mkdir(parents=True, exist_ok=True)

    response = runner.run(engine, _request(
        spec, engine, workdir, prompt="--version 이라는 말은 빼고, 2 더하기 3만 숫자로 답하라",
    ))
    if not response.ok and "로그인" in response.body:
        pytest.skip(f"{spec['id']} 가 로그인돼 있지 않다")
    assert response.ok, f"{spec['id']} 실패: {response.failure_reason} / {response.body[:200]}"
    assert ANSWER in response.body
