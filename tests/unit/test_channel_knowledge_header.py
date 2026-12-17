"""Channel-only knowledge rides the first user message so the system prompt is shared across channels."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from test_application import FakeSlackClient, write_profile
from test_pipeline import FakeComposer, build_pipeline, fail_response, make_ctx, ok_response

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.core.application import Application
from slack_cli_agent.prompt.composer import SystemPromptComposer
from slack_cli_agent.prompt.knowledge import (
    KNOWLEDGE_CHANNEL,
    KNOWLEDGE_FIXED_COMMON,
    KnowledgeLoader,
)
from slack_cli_agent.prompt.sections import REQUEST_HEADER_TITLE, CompositionContext

OWNER = Principal(user_id="U_OWNER", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)


def _loader(tmp_path: Path) -> KnowledgeLoader:
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    (knowledge / "_common.md").write_text("공통 지식 원문", encoding="utf-8")
    (knowledge / "alpha.md").write_text("알파 채널 지식", encoding="utf-8")
    (knowledge / "beta.md").write_text("베타 채널 지식", encoding="utf-8")
    local = tmp_path / "local"
    local.mkdir()
    (local / "alpha.md").write_text("알파 봇 규정", encoding="utf-8")
    return KnowledgeLoader(tmp_path / "PERSONA.md", knowledge, local_dir=local)


def test_common_fixed_part_excludes_channel_documents(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    common_alpha, _ = loader.knowledge_selection("alpha", part=KNOWLEDGE_FIXED_COMMON)
    common_beta, _ = loader.knowledge_selection("beta", part=KNOWLEDGE_FIXED_COMMON)
    assert common_alpha == common_beta
    assert "공통 지식 원문" in common_alpha
    assert "알파" not in common_alpha


def test_channel_part_holds_exactly_the_channel_documents(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    text, _ = loader.knowledge_selection("alpha", part=KNOWLEDGE_CHANNEL)
    assert "알파 채널 지식" in text and "알파 봇 규정" in text
    assert "공통 지식 원문" not in text and "베타" not in text


def _app(tmp_path: Path) -> tuple[SystemPromptComposer, Application]:
    profile = write_profile(tmp_path)
    app = Application(profile, FakeSlackClient())
    composer = app._composer()
    assert isinstance(composer, SystemPromptComposer)
    knowledge = profile.paths.knowledge
    knowledge.mkdir(parents=True, exist_ok=True)
    (knowledge / "_common.md").write_text("공통 지식 원문\n", encoding="utf-8")
    (knowledge / "alpha.md").write_text("알파 채널 지식\n", encoding="utf-8")
    (knowledge / "beta.md").write_text("베타 채널 지식\n", encoding="utf-8")
    return composer, app


def _ctx(slug: str, **kwargs: Any) -> CompositionContext:
    base: dict[str, Any] = {
        "principal": OWNER, "channel_mode": "default", "channel": "C1", "channel_slug": slug,
        "chat_level": "normal", "turn_tier": "owner", "request_header": True,
        "watch_out_dir": "/tmp/watch-out", "prompt": "안녕", "thread_ts": "1.1",
    }
    base.update(kwargs)
    return CompositionContext(**base)


def _common_prefix(a: str, b: str) -> int:
    return len(os.path.commonprefix([a, b]))


def test_two_channels_share_a_longer_system_prompt_prefix(tmp_path: Path) -> None:
    composer, app = _app(tmp_path)
    alpha = composer.compose(_ctx("alpha"))
    beta = composer.compose(_ctx("beta"))
    legacy_alpha = composer.compose(_ctx("alpha", request_header=False))
    legacy_beta = composer.compose(_ctx("beta", request_header=False))
    assert "알파 채널 지식" not in alpha and "베타 채널 지식" not in beta
    assert "공통 지식 원문" in alpha
    assert _common_prefix(alpha, beta) > _common_prefix(legacy_alpha, legacy_beta)
    assert alpha == beta
    app.close()


def test_first_turn_header_carries_the_channel_knowledge(tmp_path: Path) -> None:
    composer, app = _app(tmp_path)
    header = composer.request_header(_ctx("alpha", session_header=True))
    assert header.startswith(REQUEST_HEADER_TITLE)
    assert "알파 채널 지식" in header and "베타" not in header
    later = composer.request_header(_ctx("alpha", session_header=False))
    assert "알파 채널 지식" not in later
    app.close()


def test_channel_knowledge_text_is_available_without_the_header(tmp_path: Path) -> None:
    composer, app = _app(tmp_path)
    assert "알파 채널 지식" in composer.channel_knowledge(_ctx("alpha"))
    assert composer.channel_knowledge(_ctx("nothing")) == ""
    app.close()


def test_editing_channel_knowledge_changes_the_fingerprint(tmp_path: Path) -> None:
    composer, app = _app(tmp_path)
    ctx = _ctx("alpha")
    before = composer.instruction_fingerprint(ctx)
    (app.profile.paths.knowledge / "alpha.md").write_text("알파 채널 지식 고침\n", encoding="utf-8")
    assert composer.instruction_fingerprint(ctx) != before
    other = composer.instruction_fingerprint(_ctx("beta"))
    assert other != composer.instruction_fingerprint(ctx)
    app.close()


def test_without_the_header_flag_channel_knowledge_stays_in_the_system_prompt(tmp_path: Path) -> None:
    composer, app = _app(tmp_path)
    assert "알파 채널 지식" in composer.compose(_ctx("alpha", request_header=False))
    app.close()


class _ChannelHeaderComposer(FakeComposer):
    def request_header(self, ctx: Any) -> str:
        return "CHANNEL-NOTE" if ctx.session_header else ""

    def channel_knowledge(self, ctx: Any) -> str:
        return "CHANNEL-NOTE"


class TestPipelineSessionHeader:
    def test_header_rides_the_opening_turn_and_the_retry_but_review_text_keeps_it(self) -> None:
        pipeline, parts = build_pipeline(
            responses=[ok_response(), ok_response(), fail_response("nonzero_exit"), ok_response()],
            composer=_ChannelHeaderComposer(),
        )
        pipeline.handle(make_ctx(channel="C1", text="하나", ts="1.1", thread_ts="1.1"))
        pipeline.handle(make_ctx(channel="C1", text="둘", ts="1.2", thread_ts="1.1"))
        first, second = parts["runner"].calls
        assert first.resume is False and "CHANNEL-NOTE" in first.prompt
        assert second.resume is True and "CHANNEL-NOTE" not in second.prompt
        assert "CHANNEL-NOTE" in second.review_knowledge
        pipeline.handle(make_ctx(channel="C1", text="셋", ts="1.3", thread_ts="1.1"))
        failed, retry = parts["runner"].calls[2:]
        assert failed.resume is True and "CHANNEL-NOTE" not in failed.prompt
        assert retry.resume is False and "CHANNEL-NOTE" in retry.prompt
