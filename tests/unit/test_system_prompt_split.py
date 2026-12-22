"""The system prompt's fixed part is byte-identical across turns and ends at the cache boundary."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from application_support import system_composer
from test_application import FakeSlackClient, write_profile

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.application import Application
from slack_cli_agent.engine.claude_interactive import argv
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.prompt.cache_boundary import CACHE_BOUNDARY, strip_cache_boundary
from slack_cli_agent.prompt.sections import CompositionContext


def _ctx(request_header: bool, **turn: Any) -> CompositionContext:
    return CompositionContext(
        principal=Principal(user_id="U1", channel="C111", trust=TrustLevel.OWNER, is_direct_message=False),
        channel="C111", channel_slug="general", turn_tier="owner",
        request_header=request_header, **turn,
    )


FIRST = {
    "prompt": "에어플로우 봐줘", "thread_ts": "1762500000.000100", "asker_name": "가",
    "asker_id": "U1", "watch_run_id": "run-aaaa", "watch_out_dir": "/tmp/watch-a",
    "turn_reads_only": True, "people": (("가", "<@U1>"), ("나", "<@U2>")),
    "files": ({"name": "a.png", "mimetype": "image/png", "local_path": "/tmp/a.png"},),
}
SECOND = {
    "prompt": "배포해줘", "thread_ts": "1762599999.000900", "asker_name": "다",
    "asker_id": "U1", "watch_run_id": "run-bbbb", "watch_out_dir": "/tmp/watch-b",
    "turn_acting_tools": ("Bash(ops_ctl.sh:*)",),
}
VARIABLE = ("run-aaaa", "/tmp/watch-a", "a.png", "1762500000", "run-bbbb", "ops_ctl", "1762599999")


def test_split_is_on_by_default() -> None:
    assert RuntimeSettings().system_prompt_split is True


@pytest.mark.parametrize("request_header", [False, True])
def test_fixed_prefix_is_byte_identical_and_variable_content_is_outside_it(
    tmp_path: Path, request_header: bool,
) -> None:
    profile = write_profile(tmp_path)
    profile.paths.knowledge.mkdir(parents=True, exist_ok=True)
    (profile.paths.knowledge / "_common.md").write_text("공통 지식 원문", encoding="utf-8")
    app = Application.from_profile(profile, client=FakeSlackClient())
    composer = system_composer(app)

    first = composer.compose(_ctx(request_header, **FIRST))
    second = composer.compose(_ctx(request_header, **SECOND))

    assert first.count(CACHE_BOUNDARY) == 1 and second.count(CACHE_BOUNDARY) == 1
    prefix_a, tail_a = first.split(CACHE_BOUNDARY)
    prefix_b, tail_b = second.split(CACHE_BOUNDARY)
    assert prefix_a.encode("utf-8") == prefix_b.encode("utf-8")
    assert "공통 지식 원문" in prefix_a
    assert not any(value in prefix_a for value in VARIABLE)
    if request_header:
        assert tail_a.strip() == "" and tail_b.strip() == ""
    else:
        assert "run-aaaa" in tail_a and "run-bbbb" in tail_b
        assert tail_a != tail_b


def test_split_off_leaves_no_marker(tmp_path: Path) -> None:
    profile = write_profile(tmp_path)
    app = Application.from_profile(profile, client=FakeSlackClient())
    app._settings = app._settings.override({"system_prompt_split": False})
    assert CACHE_BOUNDARY not in system_composer(app).compose(_ctx(False, **FIRST))


def test_strip_cache_boundary_keeps_text_apart_by_a_blank_line() -> None:
    text = f"앞\n\n{CACHE_BOUNDARY}\n\n뒤"
    assert strip_cache_boundary(text) == "앞\n\n뒤"
    assert strip_cache_boundary(f"앞\n\n{CACHE_BOUNDARY}\n\n") == "앞"
    assert strip_cache_boundary("마커 없음") == "마커 없음"


def test_team_hint_reaches_a_system_prompt_flag(tmp_path: Path) -> None:
    cmd = ["claude", "-p", "--output-format", "stream-json", "--settings", "{}",
           "--system-prompt", "지침", "--", "안녕"]
    out = argv.to_interactive_argv(cmd, tmp_path, "python3")
    assert out[out.index("--system-prompt") + 1] == f"지침\n{argv.TEAM_HINT}"


def test_codex_instructions_do_not_carry_the_marker(tmp_path: Path) -> None:
    from test_engine import SETTINGS, codex_profile, request

    engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
    cmd = engine.build_command(request(resume=False, model="m", system_prompt=f"앞\n\n{CACHE_BOUNDARY}\n\n"))
    instructions = next(tok for tok in cmd if tok.startswith("developer_instructions="))
    assert CACHE_BOUNDARY not in instructions and "앞" in instructions


def test_resumed_codex_and_gemini_prompts_do_not_carry_the_marker(tmp_path: Path) -> None:
    from test_engine import SETTINGS, codex_profile, gemini_profile, request

    marked = f"앞\n\n{CACHE_BOUNDARY}\n\n"
    engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
    text = engine.prompt_with_instructions(request(resume=True, system_prompt=marked))
    assert CACHE_BOUNDARY not in text and text.startswith("앞")
    cmd = engine.build_command(request(resume=True, model="m", system_prompt=marked))
    assert not any(CACHE_BOUNDARY in tok for tok in cmd)
    gemini = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
    assert not any(CACHE_BOUNDARY in tok for tok in gemini.build_command(request(system_prompt=marked)))
