"""Assembles the system prompt from an ordered list of `PromptSection`s."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from .disk_section import DiskSpaceSection
from .flow_sections import ContinuationSection, FlowSection, MainAckSection, WorkOrderSection
from .index_rows_section import KnowledgeRowsSection, MatchedKnowledgeSection
from .knowledge import (
    KNOWLEDGE_SELECTED,
    LEARN_MARK,
    LEARN_NOTE_COUNT,
    LEARN_NOTE_COUNT_FIXED,
    KnowledgeLoader,
)
from .library import PromptLibrary
from .request_header import channel_knowledge_text, render_request_header
from .sections import (
    AdvisorSection,
    AskerSection,
    AskSection,
    AuthoritySection,
    BudgetAwareSection,
    ChannelModeSection,
    CompositionContext,
    GoalSection,
    KnowledgeSection,
    ParallelToolCallsSection,
    PresentPeopleSection,
    PromptSection,
    ReviewFormatSection,
    SilenceRuleSection,
    SlackFormatSection,
    TrustedSection,
    TurnTierSection,
    WatchSection,
    WorkStyleSection,
)
from .self_config_sections import SelfConfigDetailSection


@dataclass(frozen=True)
class PromptBudgetReport:
    """What the budget did to this one composition, in UTF-8 bytes.

    Sizes, counts, section names and a hash, never the text. The audit that carries this is
    readable by people who are not allowed to read the prompts.
    """

    #: None when no cap was in force, which is how "off" and "nothing was
    #: cut" stay apart.
    budget_bytes: int | None
    bytes_before: int
    bytes_after: int
    omitted_document_count: int
    omitted_document_bytes: int
    #: The knowledge sections' rendered text, for the Stop hook's verify
    #: (EngineRequest.review_knowledge). Not part of as_audit_dict: the audit
    #: never carries prompt text.
    knowledge_text: str = field(default="", repr=False, compare=False)
    #: Class names of the sections whose text is in the prompt, in prompt
    #: order except SlackFormatSection: it fills a placeholder and is listed last.
    sections: tuple[str, ...] = ()
    sha256: str = ""
    #: Section name to UTF-8 bytes after placeholder substitution, in prompt order.
    #: A repeated name gets "#2", "#3". Not compared: a dict cannot be hashed.
    section_bytes: dict[str, int] = field(default_factory=dict, compare=False)
    #: bytes_after minus the sum of section_bytes: text of sections that rendered blank.
    section_bytes_unattributed: int = 0

    @property
    def budget_limited(self) -> bool:
        return self.omitted_document_count > 0

    def as_audit_dict(self) -> dict[str, Any]:
        return {
            "system_prompt_budget_bytes": self.budget_bytes,
            "system_prompt_bytes_before_budget": self.bytes_before,
            "system_prompt_bytes_after_budget": self.bytes_after,
            "budget_limited": self.budget_limited,
            "omitted_document_count": self.omitted_document_count,
            "omitted_document_bytes": self.omitted_document_bytes,
            "system_prompt_sha256": self.sha256,
            "system_prompt_sections": list(self.sections),
            "system_prompt_section_bytes": dict(self.section_bytes),
            "system_prompt_section_bytes_unattributed": self.section_bytes_unattributed,
        }

log = logging.getLogger(__name__)

STATIC = "static"
SESSION = "session"
TURN = "turn"

#: Sections whose text follows the channel's configuration, so it differs
#: between channels of one tier. With a request header they ride the header of
#: the turn that opens a session instead of the system prompt, which keeps
#: the system prompt the same for every channel of a tier. The conversation
#: keeps them from there on.
_SESSION_SECTIONS = (
    ChannelModeSection, GoalSection, AdvisorSection, AskSection, WorkStyleSection,
    ParallelToolCallsSection, FlowSection, WorkOrderSection, MainAckSection, WatchSection, TrustedSection,
    AuthoritySection, ReviewFormatSection,
)
#: Sections whose text follows this one message, so a resumed turn needs the
#: current value: the header of every turn carries them.
_TURN_SECTIONS = (
    TurnTierSection, SilenceRuleSection, AskerSection, PresentPeopleSection, ContinuationSection,
    DiskSpaceSection,
    KnowledgeRowsSection, MatchedKnowledgeSection, SelfConfigDetailSection,
)


#: What hoisting keeps out of the header's reach: ReviewFormatSection follows one message
#: (a postmortem or format-review request), so it keeps riding the opening header.
_HOISTABLE_SECTIONS = tuple(kind for kind in _SESSION_SECTIONS if kind is not ReviewFormatSection)


def placement(section: PromptSection, *, hoist: bool = False) -> str:
    """Where a section's text goes when the request carries a header.

    With `hoist`, the config-following sections stay in the system prompt. The text is
    the same as in the header, so a channel whose configuration differs gets its own system
    prompt rather than a rule it does not follow.
    """
    if hoist and isinstance(section, _HOISTABLE_SECTIONS):
        return STATIC
    if isinstance(section, KnowledgeSection):
        return SESSION if section.part == KNOWLEDGE_SELECTED else STATIC
    if isinstance(section, _SESSION_SECTIONS):
        return SESSION
    return TURN if isinstance(section, _TURN_SECTIONS) else STATIC

#: Derived in docs/instruction-budget.md from the smallest supported context, never from
#: how large the prompt happens to be today.
DEFAULT_SYSTEM_PROMPT_BUDGET_BYTES = 65536


class PromptComposer(Protocol):
    """What callers need from the composer. SystemPromptComposer satisfies it."""

    def compose(self, ctx: CompositionContext) -> str:
        return self.compose_with_report(ctx)[0]

    def compose_with_report(self, ctx: CompositionContext) -> tuple[str, PromptBudgetReport]: ...


class SystemPromptComposer:
    def __init__(
        self,
        library: PromptLibrary,
        knowledge: KnowledgeLoader,
        sections: Sequence[PromptSection],
        budget_bytes: int | None = None,
        hoist_session_rules: bool = False,
    ) -> None:
        self._hoist = hoist_session_rules
        self._library = library
        self._knowledge = knowledge
        self._sections = tuple(sections)
        # None means no cap. 0 or less means off, so an operator can undo the
        # cap without a code change if it ever cuts something it should not have.
        self._budget_bytes = budget_bytes if budget_bytes and budget_bytes > 0 else None

    def _placement(self, section: PromptSection) -> str:
        return placement(section, hoist=self._hoist)

    def _hoisted(self, section: PromptSection, ctx: CompositionContext) -> bool:
        return ctx.request_header and self._hoist and placement(section) != STATIC and (
            self._placement(section) == STATIC
        )

    @staticmethod
    def _set_apart(text: str, before: str) -> str:
        """A hoisted section's text with a blank line on both sides. The neighbours it now
        sits between do not end or start with one, and run into each other without it."""
        lead = "" if not before or before.endswith("\n\n") else ("\n" if before.endswith("\n") else "\n\n")
        return lead + text.rstrip("\n") + "\n\n"

    def compose(self, ctx: CompositionContext) -> str:
        return self.compose_with_report(ctx)[0]

    def compose_with_report(self, ctx: CompositionContext) -> tuple[str, PromptBudgetReport]:
        # SlackFormatSection fills the <<SLACK_FORMAT>> placeholder other
        # sections left rather than appending its output, so it must resolve
        # after everything else is concatenated. NEVER_DISCLOSE placeholders are
        # cleared last for the same reason, once AuthoritySection could fill them.
        full_ctx = replace(ctx, library=self._library, knowledge=self._knowledge)
        parts: list[str] = []
        names: list[str] = []
        format_value = ""
        # Rendered after everything else so the budget-aware sections are told
        # what the sections that can't shrink already took. Their slot in parts
        # is reserved here to keep the composed order unchanged.
        deferred: list[tuple[int, BudgetAwareSection]] = []
        for section in self._sections:
            if ctx.request_header and self._placement(section) != STATIC:
                continue
            if not section.applies_to(full_ctx):
                continue
            if isinstance(section, BudgetAwareSection):
                deferred.append((len(parts), section))
                parts.append("")
                names.append("")
                continue
            rendered = section.render(full_ctx)
            if isinstance(section, SlackFormatSection):
                format_value = rendered
                continue
            if self._hoisted(section, ctx) and rendered.strip():
                rendered = self._set_apart(rendered, "".join(parts))
            parts.append(rendered)
            names.append(type(section).__name__ if rendered.strip() else "")
        # Measured after substitution rather than by summing each section: the
        # format body replaces a placeholder that is itself already in parts,
        # so adding both would count that text twice.
        fixed_bytes = len(
            self._substitute("".join(parts), full_ctx, format_value).encode("utf-8")
        )
        omitted_count, omitted_bytes = self._fill_deferred(
            full_ctx, parts, deferred, fixed_bytes,
        )
        text = self._substitute("".join(parts), full_ctx, format_value)
        after = len(text.encode("utf-8"))
        knowledge_text = "".join(
            parts[index] for index, section in deferred if isinstance(section, KnowledgeSection)
        )
        # Index rows are knowledge too, so the reviewer sees what the model was given.
        knowledge_text += "".join(
            part for part, name in zip(parts, names, strict=True) if name == KnowledgeRowsSection.__name__
        )
        for index, section in deferred:
            if parts[index].strip():
                names[index] = type(section).__name__
        if format_value.strip():
            names.append(SlackFormatSection.__name__)
        section_bytes = self._section_bytes(full_ctx, parts, names, format_value)
        return text, PromptBudgetReport(
            budget_bytes=self._budget_bytes,
            bytes_before=after + omitted_bytes,
            bytes_after=after,
            omitted_document_count=omitted_count,
            omitted_document_bytes=omitted_bytes,
            knowledge_text=knowledge_text.strip(),
            sections=tuple(name for name in names if name),
            sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            section_bytes=section_bytes,
            section_bytes_unattributed=after - sum(section_bytes.values()),
        )

    def _section_bytes(
        self, ctx: CompositionContext, parts: Sequence[str], names: Sequence[str], format_value: str,
    ) -> dict[str, int]:
        """UTF-8 bytes per section name after substitution. The format body is charged
        to SlackFormatSection, not to the section holding its placeholder."""
        placeholder = SlackFormatSection.PLACEHOLDER
        format_size = len(format_value.encode("utf-8"))
        result: dict[str, int] = {}
        seen: dict[str, int] = {}
        format_total = 0
        for index, part in enumerate(parts):
            name = names[index]
            substituted = len(self._substitute(part, ctx, format_value).encode("utf-8"))
            if format_value:
                inserted = part.count(placeholder) * format_size
                substituted -= inserted
                format_total += inserted
            if not name:
                continue
            seen[name] = seen.get(name, 0) + 1
            result[name if seen[name] == 1 else f"{name}#{seen[name]}"] = substituted
        if format_value.strip():
            result[SlackFormatSection.__name__] = format_total
        return result

    def instruction_fingerprint(self, ctx: CompositionContext) -> str:
        """sha256 of the system prompt with its per-turn values cleared.

        SessionManager compares this with the value the session opened with:
        claude --resume drops --append-system-prompt, so a prompt file edited
        after the session opened would never reach the resumed turns.

        The values cleared here change from one turn of the same thread to
        the next, and hashing them would open a new session (and lose the
        prompt cache) every turn: the message text (it picks the triggered
        knowledge documents and, through the tools it unlocks, the tier
        note's reach), who is present, the asker's name and mention,
        attachments, the unaddressed flag, the thread ts and the watch run id.
        What stays is what a conversation keeps from turn to turn: the
        persona, mode, format, authority and tier text, the fixed knowledge
        documents (the channel's own ones included, though they travel in the
        request header), the channel and the speaker's grants. Learned lines are
        left out too: the learner adds one at night, and a channel that
        carries them in its prompt (chat) would otherwise reset every open
        session. Where they are deferred, the count in the note is fixed.
        """
        stable = replace(
            ctx, prompt="", thread_ts="", asker_name="", asker_id="", unaddressed=False, owner_top_level=False,
            watch_run_id="", turn_reads_only=False, turn_acting_tools=(),
            people=(), files=(), missed_files=0, request_excerpts="",
        )
        text, _ = self.compose_with_report(stable)
        if stable.request_header:
            text += "\n\n" + self.moved_channel_knowledge(stable)
            text += "\n\n" + self._moved_text(stable, SESSION)
        text = "\n".join(line for line in text.split("\n") if LEARN_MARK not in line)
        text = LEARN_NOTE_COUNT.sub(LEARN_NOTE_COUNT_FIXED, text)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def request_header(self, ctx: CompositionContext) -> str:
        """The user-prompt header for a ctx composed with request_header=True
        (request_header.render_request_header): the per-request values, plus
        the sections placement() moved out of the system prompt. The session
        ones go on the turn that opens a session, the per-turn ones on every turn.
        """
        full = replace(ctx, library=self._library, knowledge=self._knowledge)
        moved = [self._moved_text(full, TURN)] if full.request_header else []
        if full.request_header and full.session_header:
            moved.insert(0, self._moved_text(full, SESSION))
        return render_request_header(full, tuple(text for text in moved if text))

    def moved_channel_knowledge(self, ctx: CompositionContext) -> str:
        return channel_knowledge_text(
            replace(ctx, library=self._library, knowledge=self._knowledge),
        )

    def moved_knowledge(self, ctx: CompositionContext) -> str:
        """The knowledge documents a ctx composed with request_header=True
        leaves out of the system prompt: the channel's own and the ones the
        request's words picked."""
        full = replace(ctx, library=self._library, knowledge=self._knowledge)
        picked = "".join(
            section.render_within(full, -1).text
            for section in self._sections
            if isinstance(section, KnowledgeSection) and self._placement(section) == SESSION
        )
        # Without a header the rows are in the system prompt, already counted.
        rows = "".join(
            section.render(full) for section in self._sections
            if full.request_header and isinstance(section, KnowledgeRowsSection)
        )
        return "\n\n".join(
            text for text in (self.moved_channel_knowledge(ctx), picked.strip(), rows.strip()) if text
        )

    def _format_value(self, ctx: CompositionContext) -> str:
        for section in self._sections:
            if isinstance(section, SlackFormatSection) and section.applies_to(ctx):
                return section.render(ctx)
        return ""

    def _moved_text(self, ctx: CompositionContext, where: str) -> str:
        """What placement() moved to `where`, rendered in section order and
        substituted the way the system prompt is."""
        ctx = replace(ctx, library=self._library, knowledge=self._knowledge)
        parts = []
        for section in self._sections:
            if self._placement(section) != where or not section.applies_to(ctx):
                continue
            parts.append(
                section.render_within(ctx, -1).text if isinstance(section, BudgetAwareSection)
                else section.render(ctx),
            )
        return self._substitute("".join(parts), ctx, self._format_value(ctx)).strip()

    def knowledge_paths(self, ctx: CompositionContext) -> tuple[str, ...]:
        """Paths of the knowledge documents this request's system prompt carries."""
        documents, _ = self._knowledge.documents(ctx.channel_slug, ctx.prompt, chat=ctx.is_chat)
        return tuple(str(doc.path) for doc in documents)

    def _substitute(self, text: str, ctx: CompositionContext, format_value: str) -> str:
        if format_value:
            text = text.replace(SlackFormatSection.PLACEHOLDER, format_value)
        if ctx.may_disclose_mechanism:
            text = text.replace(AuthoritySection.FULL_PLACEHOLDER, "")
        return text

    def _fill_deferred(
        self,
        ctx: CompositionContext,
        parts: list[str],
        deferred: Sequence[tuple[int, BudgetAwareSection]],
        fixed_bytes: int,
    ) -> tuple[int, int]:
        if not deferred:
            return 0, 0
        if self._budget_bytes is None:
            for index, section in deferred:
                parts[index] = section.render(ctx)
            return 0, 0
        remaining = self._budget_bytes - fixed_bytes
        if remaining <= 0:
            # The sections that can't shrink already filled the budget. Nothing
            # optional goes in, and the operator has to hear about it -- this is
            # a configuration error, not a request that happened to be large.
            log.warning(
                "지침 상한 %d 바이트를 줄일 수 없는 섹션만으로 채웠다 : %d 바이트",
                self._budget_bytes, fixed_bytes,
            )
            remaining = 0
        omitted_count = omitted_bytes = 0
        # Each section is offered everything left rather than a fixed 1/N
        # share: an even split leaves the first section's unused bytes
        # stranded while the next one is cut.
        for index, section in deferred:
            result = section.render_within(ctx, remaining)
            parts[index] = result.text
            remaining = max(0, remaining - len(result.text.encode("utf-8")))
            omitted_count += result.omitted_count
            omitted_bytes += result.omitted_bytes
        return omitted_count, omitted_bytes
