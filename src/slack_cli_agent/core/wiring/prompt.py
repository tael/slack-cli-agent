"""Assembly of the system prompt composer, its sections and the output guards."""

from __future__ import annotations

import json
import logging
import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from ...auth.tools import ALWAYS_SKILLS
from ...config.channel import (
    ChannelConfig,
)
from ...config.settings import retrieval_config_from
from ...guard.base import OutputGuard
from ...guard.dropline import ConfiguredLineDropGuard
from ...guard.figurative import MIN_CHARS_ENV as FIGURATIVE_MIN_CHARS_ENV
from ...guard.figurative import MODE_ENV as FIGURATIVE_MODE_ENV
from ...guard.figurative import MODEL_ENV as FIGURATIVE_MODEL_ENV
from ...guard.figurative import OUT_ENV as FIGURATIVE_OUT_ENV
from ...guard.figurative import TIMEOUT_ENV as FIGURATIVE_TIMEOUT_ENV
from ...guard.figurative import FigurativeGuard, is_chat_channel
from ...guard.lineref import BareLineRefGuard
from ...guard.mentions import (
    AddresseeGuard,
    BotMentionGuard,
    HumanMentionGuard,
    PlainMentionGuard,
)
from ...guard.pipeline import GuardPipeline
from ...guard.rewrite import RewriteLossGuard
from ...guard.watch import WatchPromiseGuard
from ...prompt.attachment_section import AttachmentSection
from ...prompt.composer import PromptComposer, SystemPromptComposer
from ...prompt.disk_section import DiskSpaceSection
from ...prompt.flow_sections import ContinuationSection, FlowSection, MainAckSection, WorkOrderSection
from ...prompt.index_rows_section import KnowledgeRowsSection, MatchedKnowledgeSection
from ...prompt.knowledge import KnowledgeLoader
from ...prompt.library import PromptLibrary
from ...prompt.retrieval import RetrievalConfig
from ...prompt.sections import (
    DEFAULT_PROMPT,
    AdvisorSection,
    AskerSection,
    AskSection,
    AuthoritySection,
    CacheBoundarySection,
    ChannelModeSection,
    GoalSection,
    KnowledgeSection,
    MemoryPathSection,
    OwnerNoteSection,
    ParallelToolCallsSection,
    PersonaSection,
    PresentPeopleSection,
    PromptSection,
    ReviewFormatSection,
    RosterSection,
    SensitiveGuardSection,
    SilenceRuleSection,
    SlackFormatSection,
    ThreadCoordsSection,
    TrustedSection,
    TurnTierSection,
    WatchBackgroundSection,
    WatchSection,
    WorkStyleSection,
    mode_prompt_names,
)
from ...prompt.self_config_sections import SelfConfigDetailSection, SelfConfigSection

if TYPE_CHECKING:
    from ..application import Application

log = logging.getLogger(__name__)


class PromptWiring:
    def __init__(self, app: Application) -> None:
        self._app = app

    def sections(self) -> list[PromptSection]:
        app = self._app
        # Sections whose text depends only on the channel and the speaker's
        # tier go before CacheBoundarySection; the ones carrying per-turn
        # values (tier reach, watch run id, speaker name, people, thread_ts,
        # attachments) go after it. The prompt cache reuses the longest
        # identical prefix. Knowledge is split the same way: documents every
        # turn carries go early, the ones a request's `when:` words picked go
        # last. Plugin sections follow all of these.
        sections: list[PromptSection] = [
            PersonaSection(),
            KnowledgeSection(part="fixed"),
            RosterSection(app._profile.roster_file),
            ChannelModeSection(mode_prompt_names(), default_prompt=DEFAULT_PROMPT),
            OwnerNoteSection(),
            GoalSection(),
            SelfConfigSection(app._profile),
            MemoryPathSection(app._profile),
            SlackFormatSection(),
            ReviewFormatSection(),
            TrustedSection(),
            SensitiveGuardSection(),
            AuthoritySection(),
            AdvisorSection(),
            AskSection(),
            WorkStyleSection(),
            ParallelToolCallsSection(),
            FlowSection(enabled=app._settings.plan_flow, main_direct=app._settings.main_direct_reads),
            WorkOrderSection(enabled=app._settings.plan_flow),
            MainAckSection(enabled=app._settings.main_ack),
            WatchSection(),
            CacheBoundarySection(enabled=app._settings.system_prompt_split),
            # The tier note's reach follows the tools this message unlocked.
            TurnTierSection(app._settings.main_direct_reads),
            ContinuationSection(),
            DiskSpaceSection(app._profile.work_root),
            WatchBackgroundSection(),
            AskerSection(peer_bot_ids=app._profile.controller_user_ids),
            PresentPeopleSection(),
            ThreadCoordsSection(),
            AttachmentSection(),
            KnowledgeRowsSection(),
            MatchedKnowledgeSection(),
            SelfConfigDetailSection(app._profile, model_id_note=app._primary_engine_class().model_id_note),
            SilenceRuleSection(),
            # Documents picked by this request's `when:` words, last.
            KnowledgeSection(part="selected"),
        ]
        sections.extend(s for p in app._plugins for s in p.prompt_sections())
        return sections

    def library(self) -> PromptLibrary:
        """The library every engine-facing guide reads, so a profile file's
        slots are filled the same way on the channel and the DM path."""
        app = self._app
        placeholders = {"OWNER_MENTION": f"<@{app._profile.owner_user_id}>"}
        # The Airflow control tool is an org-specific path, so it comes from
        # the profile.
        if app._profile.airflow_ctl is not None:
            placeholders["AIRFLOW_CTL"] = str(app._profile.airflow_ctl)
        return PromptLibrary(
            app._profile.paths.prompts,
            placeholders=placeholders,
            file_placeholders=("NEVER_DISCLOSE",),
        )

    def composer(self) -> PromptComposer:
        app = self._app
        paths = app._profile.paths
        library = self.library()
        knowledge = KnowledgeLoader(
            paths.persona / "PERSONA.md",
            paths.knowledge,
            domain_file=app._profile.domain_file,
            learned_dir=paths.learned,
            local_dir=paths.local,
            always_skills=app._settings.always_skills or ALWAYS_SKILLS,
            wiki_dir=paths.wiki,
        )
        return SystemPromptComposer(
            library,
            knowledge,
            self.sections(),
            app._settings.system_prompt_budget_bytes,
            hoist_session_rules=app._settings.system_prompt_hoist_rules,
        )

    def retrieval_config(self) -> RetrievalConfig:
        """Re-read from the profile file when it changes, so the block can be
        turned off without a restart. A block missing from a readable file
        means off."""
        app = self._app
        source = app._profile.source_file
        if source is None:
            return app._settings.retrieval_config(app._profile.state_dir)
        try:
            mtime = source.stat().st_mtime_ns
            if app._retrieval_block is None or app._retrieval_block[0] != mtime:
                data = json.loads(source.read_text(encoding="utf-8"))
                block = (data.get("settings") or {}).get("retrieval") or {}
                app._retrieval_block = (mtime, block if isinstance(block, Mapping) else {})
        except (OSError, ValueError, AttributeError):
            log.warning("프로필의 retrieval 설정을 다시 읽지 못했다. 시작 때 값을 쓴다", exc_info=True)
            return app._settings.retrieval_config(app._profile.state_dir)
        return retrieval_config_from(app._retrieval_block[1], app._profile.state_dir)

    def bot_mentions_allowed(self, channel: str) -> bool:
        """Read per request, not captured at build time, so turning the key on
        in channels.json applies without a restart like every other key."""
        app = self._app
        config = app._channels.get(channel)
        return bool(config and config.bot_mentions)

    def figurative_env(self, config: ChannelConfig | None) -> dict[str, str]:
        """Per-turn env for the Stop hook's figurative precompute
        (guard/figurative.Precompute). A fresh file path each turn: the guard
        reads and removes it, so no turn sees another turn's verdict."""
        app = self._app
        out = Path(tempfile.gettempdir()) / "sca-figurative" / f"{uuid.uuid4().hex}.json"
        return {
            FIGURATIVE_OUT_ENV: str(out),
            FIGURATIVE_MODE_ENV: "chat" if is_chat_channel(config) else "work",
            FIGURATIVE_MIN_CHARS_ENV: str(app._settings.figurative_min_chars),
            FIGURATIVE_MODEL_ENV: app._settings.figurative_model,
            FIGURATIVE_TIMEOUT_ENV: str(app._settings.figurative_timeout_sec),
        }

    def is_chat_channel(self, channel: str) -> bool:
        """Read per request, like `bot_mentions_allowed`."""
        app = self._app
        return is_chat_channel(app._channels.get(channel))

    def is_bot_or_peer(self, user_id: str) -> bool:
        """A controller is a bot even when users_info fails. Both mention
        guards read this one verdict, so a peer that AddresseeGuard keeps at
        the head has already been through BotMentionGuard's channel check."""
        app = self._app
        return user_id in app._profile.controller_user_ids or app._bot_users.is_bot(user_id)

    def guards(self) -> GuardPipeline:
        app = self._app
        guards: list[OutputGuard] = [
            PlainMentionGuard(),
            # Before AddresseeGuard: in a channel without `bot_mentions` a bot
            # mention at the head becomes a name here, so AddresseeGuard's
            # bot exception never lets one through that this guard would cut.
            BotMentionGuard(
                is_bot=self.is_bot_or_peer,
                display_name=app._names.resolve,
                allowed_in=self.bot_mentions_allowed,
                # A chat channel keeps a bot mention the request asked for.
                requested_only_in=self.is_chat_channel,
            ),
            AddresseeGuard(is_bot=self.is_bot_or_peer),
            # After AddresseeGuard so a wrong head is deleted first; what is
            # left of a person's mention becomes a plain name that notifies nobody.
            HumanMentionGuard(is_bot=self.is_bot_or_peer, display_name=app._names.resolve),
            # Before WatchPromiseGuard: its rerun comes back with the draft's
            # `[[WATCH]]` tag still attached, so the watch is read off the
            # rewritten body on the second pass instead of being stripped
            # from a draft that never goes out.
            BareLineRefGuard(),
            WatchPromiseGuard(offer_continue=app._settings.auto_resume == "on"),
            RewriteLossGuard(app._settings),
            # safe to always include — a no-op when the drop-line list is empty
            ConfiguredLineDropGuard(app._settings),
        ]
        if not app._settings.figurative_after_post:
            # Last of the built-ins so it sees the body the other guards
            # settled on; a no-op unless `figurative_check` is on.
            guards.append(FigurativeGuard(app._settings, is_chat=self.is_chat_channel))
        guards.extend(g for p in app._plugins for g in p.output_guards())
        return GuardPipeline(guards)
