"""The block at the front of the user prompt that carries what the system prompt must not."""

from __future__ import annotations

from collections.abc import Sequence

from .attachment_section import AttachmentSection
from .knowledge import KNOWLEDGE_CHANNEL
from .sections import (
    REQUEST_HEADER_TITLE,
    CompositionContext,
    ThreadCoordsSection,
    WatchBackgroundSection,
)

OWNER_TOP_LEVEL_DUTY_NOTE = (
    "이 채널에서 멘션 없는 최상위 글은 이 봇이 맡는다. "
    "소유자의 최상위 글은 이 봇에게 한 말이다. 다른 봇이나 다른 세션의 일처럼 보여도 넘기지 않는다. "
    "지시, 규칙, 불만이면 원인을 찾아 고치고 이 턴에 결과를 보고한다. "
    "감사, 동의, 확인, 마무리, 짧은 인사도 [[침묵]] 사유가 아니다. 한 줄로 답한다. "
    "정말로 답할 내용이 없을 때만 [[침묵]] 을 쓴다."
)


def channel_knowledge_text(ctx: CompositionContext) -> str:
    """The documents only this channel has (channel knowledge, its learned
    notes, the bot's local rule), unbudgeted."""
    text, _ = ctx._knowledge_or_raise().knowledge_selection(
        ctx.channel_slug, ctx.prompt, part=KNOWLEDGE_CHANNEL, chat=ctx.is_chat,
    )
    return text


def render_request_header(ctx: CompositionContext, moved: Sequence[str] = ()) -> str:
    """The per-request values that used to sit in the system prompt, as a
    block for the front of the user prompt. Same sentences as the sections
    they come from (ThreadCoords, the watch background note, Attachment), so
    the model gets the same information. "" when there is nothing to say.

    A turn that opens a session (ctx.session_header) also carries the
    channel's own knowledge documents, and `moved` is the text of the sections
    composer.placement() took out of the system prompt, which keeps the system
    prompt the same for every channel of a tier.

    Needs the composer's library on ctx for the watch note
    (SystemPromptComposer.request_header fills it).
    """
    parts: list[str] = []
    if ctx.channel:
        parts.append(ThreadCoordsSection().render(ctx).strip())
    background = WatchBackgroundSection().background_note(ctx)
    if background:
        parts.append(background.strip())
    if AttachmentSection.has_content(ctx):
        parts.append(AttachmentSection().render(ctx).strip())
    if ctx.request_excerpts.strip():
        parts.append(ctx.request_excerpts.strip())
    if ctx.session_header:
        channel_text = channel_knowledge_text(ctx)
        if channel_text:
            parts.append(channel_text)
    parts.extend(moved)
    if ctx.owner_top_level:
        parts.append(OWNER_TOP_LEVEL_DUTY_NOTE)
    if not parts:
        return ""
    return "\n\n".join([REQUEST_HEADER_TITLE, *parts])
