"""The per-turn env the engine hooks read."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..auth.principal import Principal, TrustLevel
from ..config.channel import (
    ChannelConfig,
    advisor_enabled,
)
from ..engine.base import Engine
from ..engine.environment import ACCOUNT_PIN_ENV
from ..guard import pending_ledger as _ledger
from ..guard.finish_env_diff import VERIFY_ONE_BLOCK_TIERS
from ..guard.finish_review import VERIFY_MAX_BLOCKS_ENV
from ..guard.payment_config import ENV as PAYMENT_GUARD_ENV
from ..guard.pretool.main_direct_guard import ATTACHED_IMAGES_ENV, attached_images_value
from ..guard.steering import ELIGIBLE_TIERS as STEERING_TIERS
from ..guard.steering import INBOX_ENV as STEERING_INBOX_ENV
from ..guard.steering import inbox_file
from ..jobs.claim import current_fence
from ..observability.langfuse_stage_spans import TRACE_ID_ENV, StageSpanPublisher, turn_trace_id
from ..reliability.restart import OWNER_TURN_ENV, PROFILE_EDIT_TURN_ENV, REQUEST_RECEIVED_AT_ENV, TURN_ID_ENV
from ..routing.workflow_router import gemini_shadow
from ..slack.upload_outbox import UPLOAD_OUTBOX_ENV, UploadOutbox
from .context import RequestContext
from .errors import ConfigError
from .pipeline_flow import TurnFlow
from .pipeline_ports import AdvisorEngine, ChannelListing

if TYPE_CHECKING:
    from .pipeline_deps import PipelineCore, ProfileFacts, TurnPolicy
    from .turn_basis import TurnBasis

# Same name as the pipeline module so log lines keep their %(name)s.
log = logging.getLogger("slack_cli_agent.core.pipeline")


def _gemini_shadow_env(text: str) -> dict[str, str]:
    """Shadow verdict and work kind for the trace hook's tags. Record only."""
    kind = gemini_shadow(text)
    return {"SCA_GEMINI_SHADOW": "hit" if kind else "miss", "SCA_WORK_KIND": kind or "other"}


def advisor_model(engine: Engine) -> str:
    """The advisor model of the engine this turn runs on; "" when it has
    none or the engine is a test double without the method."""
    if not isinstance(engine, AdvisorEngine):
        return ""
    try:
        return str(engine.advisor_model() or "")
    except (AttributeError, ConfigError):
        return ""


@dataclass(frozen=True, kw_only=True)
class EnvShared:
    flow: TurnFlow
    name_resolver: Callable[[str], str]
    stage_spans: StageSpanPublisher | None
    upload_outbox: UploadOutbox | None


class EngineEnv:
    def __init__(self, *, core: PipelineCore, facts: ProfileFacts, policy: TurnPolicy, shared: EnvShared) -> None:
        self._engine = core.engine
        self._invoker = core.invoker
        self._channels = core.channels
        self._owner_user_id = facts.owner_user_id
        self._restart_env = dict(facts.restart_env or {})
        self._steering_dir = facts.steering_dir
        self._pending_ledger = policy.pending_ledger
        self._payment_guard_env = policy.payment_guard_env
        self._figurative_env = policy.figurative_env
        self._flow = shared.flow
        self._name_resolver = shared.name_resolver
        self._stage_spans = shared.stage_spans
        self._upload_outbox = shared.upload_outbox

    def for_turn(
        self, ctx: RequestContext, basis: TurnBasis, *, resume: bool, start: float, advisor_active: bool,
    ) -> dict[str, str]:
        """The whole env of one turn. A later part wins a shared key, so the order is fixed."""
        config, tier, tools = basis.config, basis.tier, basis.tools
        return {
            **self._owner_restart_env(ctx, basis.principal),
            **self._hook_env(ctx.channel, config, tier, advisor_active=advisor_active),
            **self._flow.env(tier, config, tools, (ctx, resume)),
            **self._flow.delegation_env(tools, tier),
            **self._verify_cap_env(tier),
            **self._steering_env(tier),
            **(self._figurative_env(config) if self._figurative_env is not None else {}),
            # The marker's second line, so the worker can tell the turn
            # that asked for a restart (reliability/restart.py).
            **self._request_env(ctx, start),
        }

    def _owner_restart_env(self, ctx: RequestContext, principal: Principal) -> dict[str, str]:
        """Owner turns get the marker path (what lets a turn ask for a self-restart)
        and OWNER_TURN_ENV. Delegated turns still get the bot's own service/label
        lists so restart_guard only blocks self-restart instead of every launchctl
        call, while keeping RESTART_GUARD_MARKER and OWNER_TURN_ENV withheld. A
        profile editor's turn also gets PROFILE_EDIT_TURN_ENV."""
        if principal.trust is TrustLevel.OWNER and not principal.delegated:
            return {**self._restart_env, OWNER_TURN_ENV: f"{ctx.channel}:{ctx.ts}"}
        if principal.delegated:
            env = {
                k: v for k, v in self._restart_env.items() if k in ("RESTART_GUARD_LABELS", "RESTART_GUARD_SERVICES")
            }
            if principal.profile_editor:
                env[PROFILE_EDIT_TURN_ENV] = f"{ctx.channel}:{ctx.ts}"
            return env
        return {}

    def _account_pin_env(self) -> dict[str, str]:
        """The Claude account this turn runs on, read once here so the main run and every helper process share it."""
        turn_account = getattr(self._invoker, "turn_account", None)
        account = turn_account() if turn_account is not None else None
        return {ACCOUNT_PIN_ENV: account} if account else {}

    def _request_env(self, ctx: RequestContext, start: float) -> dict[str, str]:
        """Which request this is, for the engine's trace hook and the restart marker, and the account it runs on."""
        env = {
            TURN_ID_ENV: f"{ctx.channel}:{ctx.ts}", REQUEST_RECEIVED_AT_ENV: f"{start:.3f}", **self._account_pin_env(),
            # Always set, so a turn without images never inherits the parent process's list.
            ATTACHED_IMAGES_ENV: attached_images_value(ctx.files),
        }
        if self._stage_spans is not None:
            env[TRACE_ID_ENV] = turn_trace_id(ctx.channel, ctx.ts, start)
        if self._upload_outbox is not None and (directory := self._upload_outbox.open(ctx.key)) is not None:
            env[UPLOAD_OUTBOX_ENV] = str(directory)
        env.update(_gemini_shadow_env(ctx.text))
        return env

    def _hook_env(
        self,
        channel: str,
        config: ChannelConfig | None,
        tier: str,
        *,
        advisor_active: bool = False,
    ) -> dict[str, str]:
        """Per-turn env the engine's built-in Stop hook reads (finish_review):
        POST_CHANNEL is this turn's channel, ADVISOR_ACTIVE whether this turn
        runs the advisor structure, ADVISOR_MODEL its model hint, and
        ADVISOR_CHANNELS and CODE_FIRST_CHANNELS the comma-separated channel
        IDs whose channels.json entry allows the advisor or sets code_first.

        Read per turn so an edit to channels.json applies without a restart.
        A lookup that can only answer `get` (a test double, a plugin store)
        still gets the current channel judged correctly -- the hook only asks
        whether POST_CHANNEL is in the set.
        """
        channels = self._channels
        configs: Mapping[str, ChannelConfig] = (
            channels.all() if isinstance(channels, ChannelListing) else ({channel: config} if config else {})
        )
        return {
            "TURN_TIER": tier,
            "POST_CHANNEL": channel,
            "ADVISOR_ACTIVE": "1" if advisor_active else "0",
            "ADVISOR_MODEL": advisor_model(self._engine) if advisor_active else "",
            "ADVISOR_CHANNELS": ",".join(sorted(cid for cid, c in configs.items() if advisor_enabled(c))),
            "CODE_FIRST_CHANNELS": ",".join(sorted(cid for cid, c in configs.items() if c.code_first)),
            # finish_review.named_turn also blocks an owner-name turn reference written without the honorific.
            "OWNER_NAME": self._owner_name(),
            # guard/pending_ledger: "0" drops the cross-turn ledger chain.
            _ledger.OFF_ENV: "1" if self._pending_ledger else "0",
            # guard/payment_config: what the payment guards protect, from the profile.
            PAYMENT_GUARD_ENV: self._payment_guard_env,
        }

    def _verify_cap_env(self, tier: str) -> dict[str, str]:
        """SCA_FINISH_VERIFY_MAX_BLOCKS for guard/finish_review
        (resolve_rule_caps): 1 on an owner turn, unset otherwise."""
        if tier in VERIFY_ONE_BLOCK_TIERS:
            return {VERIFY_MAX_BLOCKS_ENV: "1"}
        return {}

    def _steering_env(self, tier: str) -> dict[str, str]:
        """The running job's inbox path, only on a tier that may be steered. The tier is the
        one this turn already runs as; a message in the inbox never changes it."""
        fence = current_fence()
        if self._steering_dir is None or fence is None or tier not in STEERING_TIERS:
            return {}
        return {STEERING_INBOX_ENV: str(inbox_file(self._steering_dir, fence.job_id))}

    def _owner_name(self) -> str:
        if not self._owner_user_id:
            return ""
        try:
            name = self._name_resolver(self._owner_user_id) or ""
        except Exception as exc:  # noqa: BLE001 — a lookup failure only weakens one hook rule
            log.warning("오너 이름을 찾지 못했다 : %s", exc)
            return ""
        return "" if name == self._owner_user_id else name
