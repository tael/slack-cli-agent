"""With hoisting on, the config-following rule sections ride the system prompt instead of the opening header."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from test_application import FakeSlackClient, write_profile

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.core.application import Application
from slack_cli_agent.prompt.composer import SystemPromptComposer
from slack_cli_agent.prompt.sections import CompositionContext

GOAL_MARK = "스레드 목표 완수"


def _composers(tmp_path: Path) -> tuple[SystemPromptComposer, SystemPromptComposer]:
    profile = write_profile(tmp_path)
    knowledge = profile.paths.knowledge
    knowledge.mkdir(parents=True, exist_ok=True)
    (knowledge / "alpha.md").write_text("알파 채널 지식", encoding="utf-8")
    (knowledge / "beta.md").write_text("베타 채널 지식", encoding="utf-8")
    app = Application.from_profile(profile, client=FakeSlackClient())
    base = app._composer()
    assert isinstance(base, SystemPromptComposer)
    sections = app._prompt_sections()
    off = SystemPromptComposer(base._library, base._knowledge, sections)
    on = SystemPromptComposer(base._library, base._knowledge, sections, hoist_session_rules=True)
    return off, on


def _ctx(slug: str = "alpha", **kw: object) -> CompositionContext:
    kw.setdefault("thread_ts", "1.2")
    principal = Principal(user_id="U1", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)
    return CompositionContext(
        principal=principal, channel="C1", channel_slug=slug, turn_tier="owner",
        request_header=True, session_header=True, **kw,  # type: ignore[arg-type]
    )


def test_off_keeps_rules_in_header(tmp_path: Path) -> None:
    off, _ = _composers(tmp_path)
    ctx = _ctx()
    assert GOAL_MARK not in off.compose(ctx)
    assert GOAL_MARK in off.request_header(ctx)


def test_on_moves_rules_from_header_to_system_prompt(tmp_path: Path) -> None:
    off, on = _composers(tmp_path)
    ctx = _ctx()
    system = on.compose(ctx)
    header = on.request_header(ctx)
    assert GOAL_MARK in system
    assert GOAL_MARK not in header
    assert "알파 채널 지식" in header and "알파 채널 지식" not in system
    assert len(header) < len(off.request_header(ctx))


def test_on_gives_two_channels_one_system_prompt(tmp_path: Path) -> None:
    _, on = _composers(tmp_path)
    alpha = _ctx("alpha", prompt="첫 질문", asker_name="가")
    beta = _ctx("beta", prompt="다른 질문", thread_ts="9.9")
    assert on.compose(alpha) == on.compose(beta)
    assert on.compose_with_report(alpha)[1].sha256 == on.compose_with_report(beta)[1].sha256


def test_on_chat_channel_keeps_its_own_text_and_gets_no_goal_rule(tmp_path: Path) -> None:
    _, on = _composers(tmp_path)
    chat = _ctx(chat_level="active")
    assert GOAL_MARK not in on.compose(chat)
    assert GOAL_MARK not in on.request_header(chat)
    assert on.compose(chat) != on.compose(_ctx())


def test_on_without_request_header_is_unchanged(tmp_path: Path) -> None:
    off, on = _composers(tmp_path)
    ctx = replace(_ctx(), request_header=False)
    assert on.compose(ctx) == off.compose(ctx)


def test_fingerprint_follows_a_rule_text_change_either_way(tmp_path: Path) -> None:
    _, on = _composers(tmp_path)
    ctx = _ctx()
    assert on.instruction_fingerprint(ctx) != on.instruction_fingerprint(_ctx(chat_level="active"))


def test_on_keeps_a_blank_line_between_hoisted_rules_and_their_neighbours(tmp_path: Path) -> None:
    _, on = _composers(tmp_path)
    system = on.compose(_ctx())
    index = system.index(GOAL_MARK)
    assert system[index - 2:index] == "\n\n"
    assert "다스레드 목표 완수" not in system
