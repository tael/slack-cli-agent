"""What a turn's instructions are composed from: the CompositionContext, its fingerprint and the system prompt."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from ..auth.principal import Principal, TrustLevel
from ..config.channel import ChannelConfig, advisor_enabled, airflow_admins, is_channel_operator
from ..prompt.sections import CompositionContext
from .context import RequestContext
from .pipeline_compose import compose_turn_prompt, continued
from .pipeline_env import advisor_model
from .pipeline_flow import workers_of
from .pipeline_ports import (
    FingerprintComposer,
    KnowledgePathComposer,
    OpeningInstructionsEngine,
    RequestHeaderComposer,
)

if TYPE_CHECKING:
    from .pipeline_ack import IntakeAckStage
    from .pipeline_deps import PeopleLookups, PipelineCore, ProfileFacts, WatchPorts
    from .pipeline_reply import ReplyStage
    from .present_people import PresentPeople
    from .turn_state import _Turn

# Same name as the pipeline module so log lines keep their %(name)s.
log = logging.getLogger("slack_cli_agent.core.pipeline")


def domain_applies(workdir: Path | None, home: Path) -> bool:
    """Whether to append the profile's domain knowledge this turn.

    Domain facts belong to work in a codebase, not to a chat in the bot's
    own home directory.
    """
    if workdir is None:
        return False
    try:
        workdir.resolve().relative_to(home.resolve())
    except ValueError:
        return True
    return False


class TurnView(NamedTuple):
    """The settled facts of a turn that its instructions depend on."""

    ctx: RequestContext
    principal: Principal
    channel_mode: str
    channel_slug: str
    rich: bool
    chat_level: str
    tier: str
    delegation: bool

    @classmethod
    def of(cls, turn: _Turn) -> TurnView:
        return cls(
            turn.ctx, turn.principal, turn.channel_mode, turn.channel_slug, turn.rich, turn.chat_level,
            turn.tier, turn.delegation,
        )


@dataclass(frozen=True, kw_only=True)
class RequestValues:
    """The values that differ on every request, which the fingerprint drops."""

    run_id: str = ""
    reach: tuple[bool, tuple[str, ...]] = (False, ())
    request_header: bool = False
    excerpts: str = ""
    session_header: bool = False


@dataclass(frozen=True, kw_only=True)
class CompositionShared:
    present_people: PresentPeople
    ack: IntakeAckStage
    reply: ReplyStage


class TurnComposition:
    def __init__(
        self, *, core: PipelineCore, facts: ProfileFacts, people: PeopleLookups, watch: WatchPorts,
        shared: CompositionShared,
    ) -> None:
        self._access = core.access_policy
        self._channels = core.channels
        self._composer = core.prompt_composer
        self._engine = core.engine
        self._light_workdir = facts.light_workdir
        self._name_resolver = people.name_resolver
        self._asker_is_bot = people.asker_is_bot
        self._watch_results = watch.watch_results
        self._people = shared.present_people
        self._ack = shared.ack
        self._reply = shared.reply

    def light_workdir_for(self, config: ChannelConfig | None, principal: Principal) -> Path | None:
        """The lighter work directory this turn should use, or None for the full
        one. A light_context channel routes non-owner turns to it; the owner
        always gets the full directory. None when the channel isn't
        light_context, the asker is the owner, or no light_workdir is
        configured — so the feature stays inert until an org sets the path."""
        if config and config.light_context and principal.trust is not TrustLevel.OWNER:
            return self._light_workdir
        return None

    def advisor_active(
        self, ctx: RequestContext, principal: Principal, config: ChannelConfig | None, delegation: bool,
    ) -> bool:
        """Whether this turn runs the advisor structure: the channel allows it,
        the engine serving the turn has an advisor, the turn can delegate, and
        the speaker is the owner or a channel operator. AdvisorSection and the
        Stop hook's ADVISOR_ACTIVE both read this one judgment, so the prompt
        never asks for a call the hook does not check, or the reverse."""
        if not (delegation and advisor_enabled(config) and advisor_model(self._engine)):
            return False
        if principal.trust is TrustLevel.OWNER or principal.delegated:
            return True
        asker_is_bot = principal.is_controller or ctx.from_bot or self._asker_is_bot(ctx.user)
        return is_channel_operator(
            config, ctx.user, is_bot=asker_is_bot and not principal.is_controller,
        )

    def system_prompt(self, turn: _Turn, *, resumed: bool) -> tuple[str, dict[str, Any], str, str]:
        """See pipeline_compose.compose_turn_prompt."""
        with_header = isinstance(self._composer, RequestHeaderComposer)
        engine = self._engine
        keeps_opening = isinstance(engine, OpeningInstructionsEngine) and engine.resumes_with_opening_instructions()
        context = self._context(TurnView.of(turn), RequestValues(
            run_id=turn.run_id, reach=turn.reach,
            request_header=with_header, excerpts=turn.excerpts if with_header else "",
            session_header=with_header and (not resumed or not keeps_opening),
        ))
        return compose_turn_prompt(self._composer, continued(context, turn.ctx, resumed), turn.retrieval_audit)

    def fingerprint(self, view: TurnView) -> str:
        """The composer's fingerprint of this turn's instructions, for the
        session decision (SystemPromptComposer.instruction_fingerprint). ""
        when the composer has none (a test double, a plugin) or it fails:
        SessionManager then resumes as before, and the real composition
        later in the turn raises the same error where it is reported.
        """
        composer = self._composer
        if not isinstance(composer, FingerprintComposer):
            return ""
        try:
            value = composer.instruction_fingerprint(self._context(view))
        except Exception:  # with no fingerprint, only the comparison is skipped
            log.warning("시스템 지침 지문을 만들지 못했다", exc_info=True)
            return ""
        return value if isinstance(value, str) else ""

    def knowledge_paths(self, view: TurnView) -> set[str]:
        """Paths the system prompt already carries; empty from a composer that cannot say."""
        if not isinstance(self._composer, KnowledgePathComposer):
            return set()
        return set(self._composer.knowledge_paths(self._context(view)))

    def _context(self, view: TurnView, values: RequestValues | None = None) -> CompositionContext:
        """Without `values` it skips the lookups whose results the fingerprint
        drops anyway (who is present, the asker's display name), so working
        out the fingerprint costs no Slack call."""
        ctx, principal, tier, delegation = view.ctx, view.principal, view.tier, view.delegation
        stable = values is None
        values = values or RequestValues(request_header=True)
        is_owner = principal.trust is TrustLevel.OWNER
        asker_name = "" if is_owner or stable else (self._name_resolver(ctx.user) or ctx.user)
        # controller_user_ids are bot accounts; that does not wait on bots_info.
        asker_is_bot = False if is_owner else (
            principal.is_controller or ctx.from_bot or self._asker_is_bot(ctx.user)
        )
        config = self._channels.get(ctx.channel)
        # The ledger, not the operators list, is what lets a bot act here. A delegated turn
        # holds the operator tools (ToolPolicy.operator_level), so it takes the operator note too.
        operator = principal.delegated or is_channel_operator(
            config, ctx.user, is_bot=asker_is_bot and not principal.is_controller,
        )
        return CompositionContext(
            principal=principal,
            prompt=ctx.text,
            channel_mode=view.channel_mode,
            channel_slug=view.channel_slug,
            channel=ctx.channel,
            thread_ts=ctx.thread_ts,
            is_rich=view.rich,
            asker_name=asker_name,
            asker_id="" if is_owner else ctx.user,
            asker_is_bot=asker_is_bot,
            unaddressed=ctx.unaddressed,
            chat_level=view.chat_level,
            authority_granted=self._access.is_full_authority(principal),
            # The channel's disclose_mechanism (or an extension) opens the
            # mechanism note; without this the flag never reaches the prompt.
            mechanism_open=self._access.may_disclose_mechanism(principal),
            # A light turn carries no company domain knowledge.
            include_domain=(
                self.light_workdir_for(config, principal) is None
                and domain_applies(config.workdir if config else None, Path.home())
            ),
            people=() if stable else self._people.present(ctx),
            files=ctx.files,
            missed_files=ctx.missed_files,
            watch_run_id=values.run_id,
            watch_out_dir=str(self._watch_results.result_dir),
            airflow_admin=bool(ctx.user) and ctx.user in airflow_admins(config),
            operator=operator,
            operator_full=principal.delegated or (operator and bool(config and config.operator_full)),
            advisor_enabled=self.advisor_active(ctx, principal, config, delegation),
            turn_tier=tier,
            turn_reads_only=values.reach[0],
            turn_acting_tools=values.reach[1],
            delegation=delegation,
            workers=tuple(workers_of(self._engine)) if delegation else (),
            main_ack=self._ack.main_applies(tier, config, delegation),
            owner_top_level=self._reply.owner_top_level(ctx, principal),
            request_header=values.request_header,
            session_header=values.session_header,
            request_excerpts=values.excerpts,
        )
