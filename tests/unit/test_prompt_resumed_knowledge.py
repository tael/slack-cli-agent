"""A `when:` document matched by a message reaches the turn that resumes a session."""

from __future__ import annotations

from pathlib import Path

import pytest
from application_support import system_composer
from test_application import FakeSlackClient, write_profile

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.core.application import Application
from slack_cli_agent.core.pipeline_compose import compose_turn_prompt
from slack_cli_agent.prompt.composer import SystemPromptComposer
from slack_cli_agent.prompt.sections import CompositionContext

BODY = "- 등대 점검은 두 사람이 한다"
DOCUMENT = f"<!-- when: lighthouse -->\n# 등대 절차\n\n{BODY}\n"
SKIPPED_TITLE = "지금 싣지 않은 주제별 지식"
MATCHING = "lighthouse 점검 순서 알려줘"


def _composer(tmp_path: Path) -> SystemPromptComposer:
    profile = write_profile(tmp_path)
    profile.paths.knowledge.mkdir(parents=True, exist_ok=True)
    (profile.paths.knowledge / "_lighthouse.md").write_text(DOCUMENT, encoding="utf-8")
    (profile.paths.knowledge / "_harbor.md").write_text("<!-- when: harbor -->\n# 항구\n", encoding="utf-8")
    return system_composer(Application.from_profile(profile, client=FakeSlackClient()))


def _ctx(prompt: str, *, request_header: bool = True, session_header: bool = False) -> CompositionContext:
    return CompositionContext(
        principal=Principal(user_id="U1", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False),
        channel="C1", channel_slug="general", prompt=prompt,
        request_header=request_header, session_header=session_header,
    )


def test_resumed_turn_header_carries_the_matched_body_without_the_skipped_list(tmp_path: Path) -> None:
    header = _composer(tmp_path).request_header(_ctx(MATCHING))

    assert header.count(BODY) == 1
    assert SKIPPED_TITLE not in header


def test_resumed_turn_adds_nothing_when_no_word_matches(tmp_path: Path) -> None:
    composer = _composer(tmp_path)

    header = composer.request_header(_ctx("안녕하세요"))

    assert BODY not in header and SKIPPED_TITLE not in header


@pytest.mark.parametrize(("request_header", "session_header"), [(True, True), (True, False), (False, False)])
def test_matched_body_is_sent_once(tmp_path: Path, request_header: bool, session_header: bool) -> None:
    ctx = _ctx(MATCHING, request_header=request_header, session_header=session_header)

    system, _, header, knowledge = compose_turn_prompt(_composer(tmp_path), ctx, {})

    assert (system + header).count(BODY) == 1
    assert BODY in knowledge


def test_request_words_do_not_change_the_fingerprint(tmp_path: Path) -> None:
    composer = _composer(tmp_path)

    assert composer.instruction_fingerprint(_ctx(MATCHING)) == composer.instruction_fingerprint(_ctx("안녕"))
