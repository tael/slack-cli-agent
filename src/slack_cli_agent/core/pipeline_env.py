"""Engine env, plan-gate env and participant lookups of RequestPipeline, split out of pipeline.py."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..auth.policy import EFFORT_LEVELS
from ..config.channel import (
    ChannelConfig,
    advisor_enabled,
)
from ..engine.base import (
    Engine,
)
from ..engine.environment import ACCOUNT_PIN_ENV
from ..engine.invokers import EngineInvoker
from ..engine.tool_selection import ToolSelection
from ..guard import main_direct
from ..guard import pending_ledger as _ledger
from ..guard.delegation import AGENT_DELEGATION_ENV
from ..guard.finish_env_diff import VERIFY_ONE_BLOCK_TIERS
from ..guard.finish_review import PLAN_CHECK_ENV, PLAN_OUTPUT_CHECK_ENV, PLAN_OUTPUT_MODES, VERIFY_MAX_BLOCKS_ENV
from ..guard.lite import LITE_OPEN_ENV
from ..guard.lite_change import OWNER_TIERS
from ..guard.payment_config import ENV as PAYMENT_GUARD_ENV
from ..guard.plan_agent import EFFORT_ENV as PLAN_EFFORT_ENV
from ..guard.plan_agent import NOWAIT_ENV as PLAN_NOWAIT_ENV
from ..guard.plan_start import INTAKE_ENV as PLAN_INTAKE_ENV
from ..guard.plan_start import INTAKE_SCHEMA_ENV as PLAN_INTAKE_SCHEMA_ENV
from ..guard.plan_start import REFINE_ENV as PLAN_REFINE_ENV
from ..guard.plan_start import REFINE_MODES as PLAN_REFINE_MODES
from ..guard.plan_start import SOURCES_ENV as PLAN_SOURCES_ENV
from ..guard.plan_start import WORKFLOWS_ENV as PLAN_WORKFLOWS_ENV
from ..guard.plan_steps import SKILLS_ENV as PLAN_SKILLS_ENV
from ..guard.plan_steps import STEPS_ENV as PLAN_STEPS_ENV
from ..guard.plan_steps import scan_skills
from ..guard.pretool.main_direct_guard import ATTACHED_IMAGES_ENV, attached_images_value
from ..guard.pretool.plan_gate import INTAKE_INJECT_ENV, PLAN_GATE_ENV
from ..guard.pretool.plan_gate import SKILL_NAMES_ENV as PLAN_SKILL_NAMES_ENV
from ..guard.short_call import SHORT_CALL_ENV
from ..guard.short_call import kind as short_kind
from ..guard.steering import ELIGIBLE_TIERS as STEERING_TIERS
from ..guard.steering import INBOX_ENV as STEERING_INBOX_ENV
from ..guard.steering import inbox_file
from ..jobs.claim import current_fence
from ..observability.langfuse_stage_spans import TRACE_ID_ENV, StageSpanPublisher, turn_trace_id
from ..prompt.sections import (
    flow_applies,
)
from ..reliability.restart import REQUEST_RECEIVED_AT_ENV, TURN_ID_ENV
from ..routing.route_activation import RouteActivation
from ..routing.workflow_router import gemini_shadow
from ..session.awaiting import AwaitingPort
from .context import RequestContext, is_continuation
from .errors import ConfigError
from .pipeline_ports import (
    AgentTableEngine,
    ChannelListing,
    ChannelLookupPort,
)
from .ports import HandleOutcome
from .turn_decisions import legacy_session_names as legacy_session_names

log = logging.getLogger("slack_cli_agent.core.pipeline")

# The thread read for who is present starts with the turn and is shared by the two composes of its prompt (the early
# engine start, then the user prompt). A later turn on the same message (auto resume) reads again.
_PEOPLE_MEMO_SEC = 10.0

_People = tuple[tuple[str, str], ...]
_PeopleKey = tuple[str, str, str]


def _plan_effort_env(effort: str) -> dict[str, str]:
    return {PLAN_EFFORT_ENV: effort} if effort in EFFORT_LEVELS else {}


def _plan_nowait_env(wait: bool) -> dict[str, str]:
    return {} if wait else {PLAN_NOWAIT_ENV: "1"}


def _gemini_shadow_env(text: str) -> dict[str, str]:
    """Shadow verdict and work kind for the trace hook's tags. Record only."""
    kind = gemini_shadow(text)
    return {"SCA_GEMINI_SHADOW": "hit" if kind else "miss", "SCA_WORK_KIND": kind or "other"}


class _PeopleMemo:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[_PeopleKey, tuple[float, Future[_People]]] = {}

    def future(self, key: _PeopleKey, now: float, read: Callable[[], _People]) -> Future[_People]:
        with self._lock:
            self._items = {k: v for k, v in self._items.items() if now - v[0] < _PEOPLE_MEMO_SEC}
            if (hit := self._items.get(key)) is not None:
                return hit[1]
            future: Future[_People] = Future()
            self._items[key] = (now, future)
        threading.Thread(target=self._read, args=(future, read), name="people-read", daemon=True).start()
        return future

    @staticmethod
    def _read(future: Future[_People], read: Callable[[], _People]) -> None:
        try:
            future.set_result(read())
        except BaseException as exc:  # noqa: BLE001 - handed to the waiting caller
            future.set_exception(exc)

    def forget(self, key: _PeopleKey, future: Future[_People]) -> None:
        with self._lock:
            if (hit := self._items.get(key)) is not None and hit[1] is future:
                del self._items[key]


class EngineEnvMixin:
    """Mixin for RequestPipeline: the per-turn env the engine hooks read, and who is present."""

    if TYPE_CHECKING:
        _engine: Engine
        _call_names: tuple[str, ...]
        _awaiting: AwaitingPort | None
        _invoker: EngineInvoker
        _stage_spans: StageSpanPublisher | None
        _channels: ChannelLookupPort
        _pending_ledger: bool
        _payment_guard_env: str
        _owner_user_id: str
        _name_resolver: Callable[[str], str]
        _participants: Callable[[str, str], tuple[tuple[str, str], ...]] | None
        _monotonic: Callable[[], float]
        _plan_gate_responses: int
        _plan_workflows: Mapping[str, str]
        _plan_intake: bool
        _plan_effort: str
        _plan_prestart_wait: bool
        _plan_refine: str
        _plan_intake_inject: bool
        _plan_steps: bool
        _lite_open: bool
        _main_direct_reads: bool
        _lite_env: Mapping[str, str]
        _route_activation: RouteActivation
        _plan_skills_dir: Path | None
        _plan_intake_check: bool
        _plan_intake_schema: int
        _plan_output_check: str
        _steering_dir: Path | None

        def _can_delegate(self, tools: ToolSelection) -> bool: ...

        def _route_shadow_fields(self, ctx: RequestContext, resumed: bool) -> dict[str, Any]: ...

        def _advisor_model(self) -> str: ...

        def _skip_absorbed(self, ctx: RequestContext) -> HandleOutcome | None: ...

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
        env.update(_gemini_shadow_env(ctx.text))
        return env

    def _engine_env(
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
            "ADVISOR_MODEL": self._advisor_model() if advisor_active else "",
            "ADVISOR_CHANNELS": ",".join(sorted(cid for cid, c in configs.items() if advisor_enabled(c))),
            "CODE_FIRST_CHANNELS": ",".join(sorted(cid for cid, c in configs.items() if c.code_first)),
            # # finish_review.named_turn also blocks an owner-name turn reference written without the honorific.
            "OWNER_NAME": self._owner_name(),
            # guard/pending_ledger: "0" drops the cross-turn ledger chain.
            _ledger.OFF_ENV: "1" if self._pending_ledger else "0",
            # guard/payment_config: what the payment guards protect, from the profile.
            PAYMENT_GUARD_ENV: self._payment_guard_env,
        }

    #: Tiers whose turn the Stop hook's model verify blocks at most once.
    VERIFY_ONE_BLOCK_TIERS: frozenset[str] = VERIFY_ONE_BLOCK_TIERS

    def _verify_cap_env(self, tier: str) -> dict[str, str]:
        """SCA_FINISH_VERIFY_MAX_BLOCKS for guard/finish_review
        (resolve_rule_caps): 1 on an owner turn, unset otherwise."""
        if tier in self.VERIFY_ONE_BLOCK_TIERS:
            return {VERIFY_MAX_BLOCKS_ENV: "1"}
        return {}

    def _steering_env(self, tier: str) -> dict[str, str]:
        """The running job's inbox path, only on a tier that may be steered. The tier is the
        one this turn already runs as; a message in the inbox never changes it."""
        fence = current_fence()
        if self._steering_dir is None or fence is None or tier not in STEERING_TIERS:
            return {}
        return {STEERING_INBOX_ENV: str(inbox_file(self._steering_dir, fence.job_id))}

    def _plan_flow_on(self, tier: str, config: ChannelConfig | None) -> bool:
        """PLAN_GATE is positive and FlowSection applies (same flow_applies)."""
        chat = config is not None and (config.chat == "active" or config.mode == "chat")
        return self._plan_gate_responses > 0 and flow_applies(tier, chat=chat)

    def _planner_bypassed(self, tier: str, delegation: bool) -> bool:
        """A single-loop turn without plan steps runs no planner: one rule for the env and the prompt."""
        return not self._plan_steps and main_direct.applies(self._main_direct_reads, tier, delegation)

    def _planner_named(self, tier: str, config: ChannelConfig | None) -> bool:
        """The prompt of a delegating turn tells the main to call the planner first."""
        return self._plan_flow_on(tier, config) and not self._planner_bypassed(tier, True)

    def _plan_gate_applies(
        self, tier: str, config: ChannelConfig | None, tools: ToolSelection | None,
        routed: tuple[RequestContext, bool] | None,
    ) -> bool:
        """A continuation that resumes its session goes on under the earlier plan: no gate, no planner call.

        A new session holds none of that work, so it plans as any turn does. A step ledger keeps the
        flow on: its approval gate follows the turn that wrote it.
        """
        if tools is None or not self._can_delegate(tools) or not self._plan_flow_on(tier, config):
            return False
        return self._plan_steps or routed is None or not (routed[1] and is_continuation(routed[0]))

    def _plan_gate_env(
        self,
        tier: str,
        config: ChannelConfig | None,
        tools: ToolSelection | None = None,
        routed: tuple[RequestContext, bool] | None = None,
    ) -> dict[str, str]:
        """PLAN_GATE and the planner's parameters; {} (no plan) on a turn that cannot delegate.

        `routed` is the request and whether its session resumes; with it, a workflow the profile
        activated adds the env of its existing path (routing/route_activation)."""
        if not self._plan_gate_applies(tier, config, tools, routed):
            return {}
        if self._planner_bypassed(tier, True):
            # Everything else here is read by the planner or against its plan file.
            return self._short_call_env(routed)
        env = {PLAN_GATE_ENV: str(self._plan_gate_responses)}
        env.update(self._short_call_env(routed))
        env.update(_plan_effort_env(self._plan_effort))
        env.update(_plan_nowait_env(self._plan_prestart_wait))
        skills = scan_skills(self._plan_skills_dir) if self._plan_skills_dir is not None else []
        # Installed skills are sources too; without them the planner names systems it cannot reach.
        sources = self._plan_sources(tools, skills)
        if self._plan_workflows:
            env[PLAN_WORKFLOWS_ENV] = json.dumps(self._plan_workflows, ensure_ascii=False)
        if self._plan_intake:
            env[PLAN_INTAKE_ENV] = "1"
            if self._plan_intake_schema == 2:
                env[PLAN_INTAKE_SCHEMA_ENV] = "2"
            if self._plan_intake_inject:
                env[INTAKE_INJECT_ENV] = "1"
            if self._plan_intake_check:
                env[PLAN_CHECK_ENV] = "1"
            if self._plan_output_check in PLAN_OUTPUT_MODES:
                env[PLAN_OUTPUT_CHECK_ENV] = self._plan_output_check
        if self._lite_open:
            env[LITE_OPEN_ENV] = "1"
        if tier in OWNER_TIERS:
            env.update(self._lite_env)
        if routed is not None and self._route_activation.workflows:
            ctx, resumed = routed
            env.update(self._route_activation.env(
                self._route_shadow_fields(ctx, resumed), ctx.text, owner=tier in OWNER_TIERS,
            ))
        if self._plan_refine in PLAN_REFINE_MODES:
            env[PLAN_REFINE_ENV] = self._plan_refine
        env.update(self._plan_steps_env(skills))
        if sources and (self._plan_intake or self._plan_steps):
            env[PLAN_SOURCES_ENV] = json.dumps(sources, ensure_ascii=False)
        if skills:
            env[PLAN_SKILL_NAMES_ENV] = json.dumps([s["name"] for s in skills], ensure_ascii=False)
        return env

    def _plan_steps_env(self, skills: list[dict[str, str]]) -> dict[str, str]:
        if not self._plan_steps:
            return {}
        listed = [{"name": s["name"], "description": s["description"]} for s in skills]
        return {PLAN_STEPS_ENV: "1", PLAN_SKILLS_ENV: json.dumps(listed, ensure_ascii=False)}

    def _short_call_env(self, routed: tuple[RequestContext, bool] | None) -> dict[str, str]:
        kind = self._short_call_kind(routed[0]) if routed is not None else ""
        return {SHORT_CALL_ENV: kind} if kind else {}

    def _short_call_kind(self, ctx: RequestContext) -> str:
        """"" keeps the planner, as does a message that may answer the bot's pending question or carries files."""
        kind = "" if ctx.files else short_kind(ctx.text, self._call_names)
        if not kind or self._awaiting is None:
            return kind
        return "" if self._awaiting.is_awaiting(ctx.channel, ctx.thread_ts) else kind

    def _plan_sources(self, tools: ToolSelection | None, skills: list[dict[str, str]]) -> list[str]:
        """Tool names then skill names, without repeats."""
        names = list(tools.names) if tools is not None else []
        return list(dict.fromkeys([*names, *(s["name"] for s in skills)]))

    def _turn_plan_sources(self, tools: ToolSelection) -> list[str]:
        skills = scan_skills(self._plan_skills_dir) if self._plan_skills_dir is not None else []
        return self._plan_sources(tools, skills)

    def _delegation_env(self, tools: ToolSelection, tier: str = "") -> dict[str, str]:
        """AGENT_DELEGATION for the guard hooks and the planner, set when
        _can_delegate, and MAIN_DIRECT_ENV on a single-loop turn. Independent of PLAN_GATE."""
        if not self._can_delegate(tools):
            return {}
        # The names let the planner offer only workers this profile registers
        # (plan_start.registered_workers).
        agents = self._workers()
        env = {AGENT_DELEGATION_ENV: ",".join(agents) or "1"}
        if main_direct.applies(self._main_direct_reads, tier, True):
            env[main_direct.MAIN_DIRECT_ENV] = main_direct.env_value(
                agents, with_skill=main_direct.SKILL_TOOL in tools.names,
                mcp=tuple(name for name in tools.names if name.startswith("mcp__")),
            )
        return env

    def _worker_names(self) -> tuple[str, ...]:
        """The subagent names of the engine's profile; () on a test double."""
        return tuple(self._workers())

    def _workers(self) -> Mapping[str, Any]:
        engine = self._engine
        if not isinstance(engine, AgentTableEngine):
            return {}
        try:
            agents = engine.agent_table()
        except (AttributeError, ConfigError):
            return {}
        return agents if isinstance(agents, Mapping) else {}

    def _owner_name(self) -> str:
        if not self._owner_user_id:
            return ""
        try:
            name = self._name_resolver(self._owner_user_id) or ""
        except Exception as exc:  # noqa: BLE001 — a lookup failure only weakens one hook rule
            log.warning("오너 이름을 찾지 못했다 : %s", exc)
            return ""
        return "" if name == self._owner_user_id else name

    def _begin_turn(self, ctx: RequestContext) -> HandleOutcome | None:
        """The done outcome of a request an earlier reply absorbed; otherwise starts the lookups the turn will need."""
        if (skipped := self._skip_absorbed(ctx)) is None:
            self._prefetch_people(ctx)
        return skipped

    def _prefetch_people(self, ctx: RequestContext) -> None:
        """Starts the thread read the prompt will ask for, so its Slack call runs beside the turn's own setup."""
        if self._participants is not None:
            self._people_future(ctx)

    def _people_future(self, ctx: RequestContext) -> tuple[_PeopleMemo, _PeopleKey, Future[_People]]:
        participants = self._participants
        assert participants is not None
        memo: _PeopleMemo = self.__dict__.setdefault("_people_memo", _PeopleMemo())
        key = (ctx.channel, ctx.thread_ts, ctx.ts)
        return memo, key, memo.future(key, self._monotonic(), lambda: participants(ctx.channel, ctx.thread_ts))

    def _present_people(self, ctx: RequestContext) -> _People:
        # A lookup failure just omits this from the prompt; it must not block the reply.
        if self._participants is None:
            return ()
        memo, key, future = self._people_future(ctx)
        try:
            return future.result()
        except Exception as exc:  # noqa: BLE001 — a lookup failure must not block the reply, just omit this from the prompt
            memo.forget(key, future)
            log.warning("함께 있는 사람을 세지 못했다 : %s", exc)
            return ()
