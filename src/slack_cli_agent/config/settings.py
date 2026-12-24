"""Runtime constants."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..prompt.composer import DEFAULT_SYSTEM_PROMPT_BUDGET_BYTES
from ..prompt.retrieval import RetrievalConfig, RetrievalRoot


def retrieval_config_from(block: Mapping[str, Any] | None) -> RetrievalConfig:
    """Unreadable values fall back to the defaults, and enabled stays off unless it is exactly true."""
    block = block if isinstance(block, Mapping) else {}
    base = RetrievalConfig(enabled=False)

    def number(key: str, default: Any, kind: type) -> Any:
        value = block.get(key, default)
        if isinstance(value, bool):
            return default
        try:
            return kind(value)
        except (TypeError, ValueError):
            return default

    def strings(key: str) -> tuple[str, ...]:
        value = block.get(key)
        if not isinstance(value, list):
            return ()
        return tuple(v for v in value if isinstance(v, str) and v)

    def root(key: str) -> str | None:
        value = block.get(key)
        return str(Path(value).expanduser()) if isinstance(value, str) and value else None

    roots = list(base.roots)
    memory_root = root("memory_root")
    if memory_root:
        roots = [RetrievalRoot(memory_root, "memory") if r.kind == "memory" else r for r in roots]
    vault_root = root("vault_root")
    if vault_root:
        roots.insert(0, RetrievalRoot(vault_root, "vault"))
    private_root = root("private_root")
    deny = list(base.deny_globs)
    if private_root:
        deny.append(private_root + "/**")
    deny.extend(strings("deny_globs"))

    return replace(
        base,
        roots=tuple(roots),
        deny_globs=tuple(deny),
        enabled=block.get("enabled") is True,
        max_bytes=number("max_bytes", base.max_bytes, int),
        top_k=number("top_k", base.top_k, int),
        min_score=number("min_score", base.min_score, float),
        index_ttl_sec=max(0.0, number("index_ttl_sec", base.index_ttl_sec, float)),
    )


DEFAULT_MAX_CONCURRENT = 10


@dataclass(frozen=True)
class RuntimeSettings:
    request_timeout_sec: float = 900
    #: Seconds of no output after the prompt before an early engine is ended and rerun cold; 0 only logs.
    silent_engine_kill_sec: float = 0
    slow_report_sec: float = 800
    review_slow_report_sec: float = 800
    # Catches wall-clock vs. monotonic clock drift.
    sleep_gap_suspect_sec: float = 30
    max_concurrent: int = DEFAULT_MAX_CONCURRENT

    slack_chunk: int = 3500
    markdown_block_limit: int = 12000

    session_ttl_hours: int = 24
    channel_session_ttl_days: int = 7

    catchup_window_sec: float = 7200
    catchup_max_window_sec: float = 86400
    catchup_thread_lookback_sec: float = 7 * 86400
    # Only covers Slack read lag.
    catchup_grace_sec: float = 120

    # Calling faster than this returns ok with an empty list instead of a 429.
    history_min_interval_sec: float = 2.0
    history_read_tries: int = 3
    history_read_pause_sec: float = 2.0
    history_max_msgs: int = 40
    history_max_chars: int = 12000
    #: How many conversations_replies pages read_full_thread follows via next_cursor
    #: before stopping. A thread longer than one page returns its replies
    #: oldest-first, so without this the most recent replies are dropped.
    history_max_pages: int = 10
    #: Cap on the assembled system prompt, in UTF-8 bytes. 0 or less turns the
    #: cap off.
    system_prompt_budget_bytes: int = DEFAULT_SYSTEM_PROMPT_BUDGET_BYTES
    #: Recent top-level posts shown on a new session's first turn; light_context
    #: turns use the smaller pair. Apart from history_max_chars.
    channel_recent_msgs: int = 10
    channel_recent_chars: int = 4000
    channel_recent_light_msgs: int = 5
    channel_recent_light_chars: int = 2000
    channel_recent_msg_chars: int = 400
    channel_recent_cache_sec: float = 60.0
    linked_thread_max: int = 3
    #: Cap on total characters of linked-thread notes. Each linked body is cut by
    #: history_max_chars but the sum has no other cap. 0 or less turns it off.
    linked_thread_note_max_chars: int = 12000

    socket_reconnect_limit: int = 4
    socket_error_limit: int = 8
    health_interval_sec: float = 30
    # How long to wait before re-checking bot identity after a failed
    # auth_test. Caching a failure forever would make a transient outage look
    # permanent; retrying on every check would multiply API calls during one.
    identity_retry_interval_sec: float = 60
    # How long the worker sleeps when the queue is empty. 0 would busy-poll and
    # pin a core.
    queue_idle_sleep_sec: float = 0.5
    shutdown_grace_sec: float = 330

    watch_check_interval_sec: float = 300
    watch_job_min_gap_sec: float = 300
    #: Spacing between interim "still running" posts for one watch. Never
    #: shorter than min_gap + interval, the cadence of the checks themselves.
    watch_progress_gap_sec: float = 1800
    #: Interim posts per watch; after that only the give-up path speaks.
    watch_progress_max_reports: int = 3
    watch_job_max_age_sec: float = 24 * 3600
    #: How many engine calls one watch may spend. Reaching it hands the job to
    #: `expired`, which sends the owner a give-up report instead of going quiet.
    watch_job_max_checks: int = 20
    #: Follow-up turns a failed or given-up watch chain may queue before it escalates.
    watch_followup_max: int = 2
    #: Checks at the base gap before an undecided watch (no exit status to
    #: read) starts spacing its engine calls out.
    watch_backoff_free_checks: int = 6
    #: Checks per step once spacing starts; each step doubles the gap.
    watch_backoff_block_checks: int = 6
    #: Ceiling of the spacing, as a multiple of watch_job_min_gap_sec.
    watch_backoff_max_multiplier: float = 4.0
    #: Model for the undecided check turn, which only looks and answers one
    #: tag. Empty keeps the requester's model. The report turn after an exit
    #: status and the verdict turns keep the requester's model. It applies only
    #: when the primary model is itself a Claude model.
    watch_check_model: str = "sonnet"
    #: Must stay above watch_job_max_age_sec: a job still in the queue needs
    #: its result file.
    watch_result_retain_sec: float = 48 * 3600
    watch_result_cleanup_interval_sec: float = 3600

    roster_refresh_sec: float = 12 * 3600
    #: Pattern an account handle must match to enter the roster. Empty skips the check.
    roster_handle_pattern: str = r"\."

    owner_only_audit_interval_sec: float = 6 * 3600

    usage_check_interval_sec: float = 3600
    usage_check_timeout_sec: float = 60

    service_watch_interval_sec: float = 300

    late_rewrite_min_ratio: float = 0.6
    late_rewrite_min_chars: int = 200

    #: When on, the pending ledger records what an owner turn's answer left open,
    #: replays it before the next turn, and blocks a turn that ends without touching
    #: it. Off drops only that chain; same-turn deferral blocking stays.
    pending_ledger: bool = True

    #: off, shadow (records the decision only) or on. A turn that leaves work
    #: behind queues a synthetic owner turn in the same thread.
    auto_resume: str = "off"
    auto_resume_max_continuations: int = 2
    auto_resume_budget_sec: float = 5400
    auto_resume_daily_cap: int = 10

    #: A separate model rewrites figurative wording before posting.
    #: Work-channel replies shorter than figurative_min_chars are skipped,
    #: chat-channel replies never are.
    figurative_check: bool = False
    figurative_min_chars: int = 80
    figurative_model: str = "sonnet"
    figurative_timeout_sec: float = 45
    #: Run the figurative check after posting and fix the message with
    #: chat.update, instead of holding the post for the model call. The first
    #: notification preview then shows the uncorrected text. Applies only to a
    #: reply that went up as one message.
    figurative_after_post: bool = False
    #: Run the corrector inside the Stop hook beside verify, on the same draft,
    #: and use its verdict in the guard. The guard runs it itself when the body
    #: differs.
    figurative_in_stop_hook: bool = True

    #: Pass the system prompt with --system-prompt and put a cache boundary
    #: between the fixed sections and the per-speaker / per-request ones.
    #: Claude Code then caches the fixed part on its own, but it also drops
    #: Claude Code's default instructions. Engines that do not honour the
    #: marker get the prompt with it removed.
    system_prompt_split: bool = True

    #: With the request header, keep the rule sections that follow the channel's
    #: configuration (mode prompt, goal, ask, work style, flow, watch, advisor) in the system
    #: prompt instead of the header of the turn that opens a session. They are the same
    #: every turn, so the prompt cache reads them; channels with the same configuration share
    #: one system prompt. Changing it starts new sessions, because the instruction
    #: fingerprint moves.
    system_prompt_hoist_rules: bool = False

    #: Answer a non-owner's DM with an isolated read-only turn instead of
    #: ignoring it.
    dm_reply: bool = False
    #: Replies one person gets a day; the first DM past it gets one notice,
    #: later ones are only recorded. 0 means no cap.
    dm_daily_limit: int = 50
    #: A person's probe count for the day that warns the owner.
    dm_probe_warn_at: tuple[int, ...] = (2, 5)
    #: Empty uses the engine's own model.
    dm_model: str = ""
    #: KST hour the daily DM report goes out, for yesterday.
    dm_report_hour: int = 9
    dm_report_interval_sec: float = 600
    #: With `dm_reply` off, still record a colleague's refused DM (who and
    #: what) and keep the daily report running. A day without attempts sends
    #: nothing in this mode.
    dm_attempt_log: bool = True
    #: With `dm_reply` off, the line posted back to a colleague's DM so the
    #: refusal is not silent. Empty posts nothing.
    dm_off_notice: str = ""

    #: Path of the hook that sends turns to Langfuse. Empty is off; a path that exists
    #: is attached to Stop and SessionEnd.
    langfuse_hook: str = ""

    progress_tick_sec: float = 3
    progress_idle_sec: float = 45

    # Stall detection fires at 3x the heartbeat interval.
    heartbeat_interval_sec: float = 5
    heartbeat_stale_sec: float = 15
    #: How often a running worker sweeps for jobs a crashed worker left behind.
    #: Above heartbeat_stale_sec, so a worker that is merely slow to beat once
    #: isn't treated as dead.
    stale_reclaim_interval_sec: float = 60
    #: Lock wait for the DB calls a Slack event makes on the socket handler
    #: thread. Slack acks before the handler runs, so this does not affect that
    #: event's ack -- it caps how long one of the ten pool slots is held, which
    #: is what delays the events behind it.
    ingress_lock_budget_sec: float = 0.25
    job_max_attempts: int = 3
    # How long finished jobs are kept before deletion. Must exceed
    # catchup_max_window_sec — if shorter, catch-up would treat an
    # already-answered message as unanswered and reply to it twice.
    job_retention_sec: float = 7 * 86400
    job_purge_interval_sec: float = 3600
    #: How long ended connection epochs are kept. Must exceed the catch-up grace:
    #: deleting an epoch loses the basis for recovering that gap.
    epoch_retention_sec: float = 7 * 86400
    epoch_purge_interval_sec: float = 3600
    # Admin command claims. Retention must exceed the catch-up window for the
    # same reason job rows do: a command whose reaction mark failed to post is
    # found again, and the claim row is the only thing left stopping a second
    # run.
    admin_claim_retention_sec: float = 7 * 86400
    # Failed claims are kept far longer: their mark is `x`, which catch-up does
    # not read as done, so the message stays findable until it ages out of
    # catchup_max_window_sec. This must outlast that by a wide margin.
    admin_claim_failure_retention_sec: float = 30 * 86400
    admin_claim_purge_interval_sec: float = 3600
    # How long a claim may stay RUNNING before it is treated as a process that
    # died mid-command. There is no heartbeat on a claim, so this is set well
    # past any real command -- taking a claim from a process that is still
    # working would post x on a command that then succeeds.
    admin_claim_stale_sec: float = 3600
    attachment_cleanup_interval_sec: float = 3600
    catchup_retry_interval_sec: float = 30
    connection_catchup_interval_sec: float = 30
    # Lease held while sweeping a claimed span. A short lease would let a
    # second worker grab a span still in progress.
    catchup_lease_sec: float = 600
    pending_report_flush_interval_sec: float = 30
    guard_deny_notify_interval_sec: float = 5
    stale_review_sweep_interval_sec: float = 600
    # How often to check whether the learning batch should run; schedule.py
    # decides the actual daily run.
    learning_batch_interval_sec: float = 600
    # KST hour learning starts; before this, that day's records aren't all in yet.
    learning_run_hour: int = 22
    # A channel-day with fewer recorded requests than this is not sent to the
    # analyzer; its record is carried over and analyzed with the next day's.
    # A correction in the day's questions overrides this. 1 or less turns the
    # gate off.
    learning_min_entries: int = 3
    # Longest a carried-over record waits before analysis is forced, whatever
    # the volume. Must be 1 or more.
    learning_max_defer_days: int = 7
    # Empty delegates to the running engine's own configured model: a literal
    # here is not a valid model name on every engine.
    learning_model: str = ""
    learning_effort: str = "medium"
    learning_thread_reply_limit: int = 50

    # Left empty rather than guessed — a guessed value would produce a
    # fabricated percentage.
    context_limit: Mapping[str, int] = field(default_factory=dict)

    # Channels declared owner-only. Token usage rows and slow-request reports
    # go out only there.
    owner_only_channels: frozenset[str] = frozenset()

    # An upper bound, not an observed rate: the slow-request breakdown it feeds
    # is an approximation. The stream split
    # (observability.stream_breakdown) needs none of it.
    assumed_tokens_per_sec: float = 40

    # Subagent and tool timings for the slow-request report, read from the
    # Langfuse trace store. Off by default: a deployment with no Langfuse
    # should never shell out looking for one.
    langfuse_trace_enabled: bool = False
    # Shell words that run a ClickHouse query given as the last argument.
    # Empty keeps observability.langfuse_trace's own default.
    langfuse_query_command: tuple[str, ...] = ()
    langfuse_query_timeout_sec: float = 10.0
    # Names each turn's Langfuse trace and adds a "Slack Turn" span (request
    # receipt to post) with the bot's own stages (stage_sec) as child spans, sent
    # over OTLP. Needs langfuse_env_file and the Langfuse hook attached to the
    # engine, which adopts the trace id the bot passes.
    langfuse_stage_spans: bool = False
    # KEY=VALUE file holding LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY and
    # LANGFUSE_BASE_URL, the file the hook's launcher sources.
    langfuse_env_file: str = ""

    base_tools: tuple[str, ...] = ("Read", "Grep", "Glob")
    owner_tools: tuple[str, ...] = ()
    # Owner turns also get the MCP servers of the operator's own Claude Code
    # (~/.claude.json), read at boot.
    inherit_operator_mcp: bool = False
    # Tools a channel operator gets, named one by one. Not derived from
    # owner_tools: that list names whole servers. Server wildcards in any
    # spelling (mcp__s__*, mcp__s, a bare server name) and browser actions here
    # are dropped.
    operator_tools: tuple[str, ...] = ()
    # The lookup bundle every non-owner turn gets on top of base_tools:
    # read-only MCP tools and scoped read wrappers, named one by one. Server
    # wildcards, browser actions and the bare write tools are dropped.
    readonly_tools: tuple[str, ...] = ()

    # Skills granted on every ordinary turn as `Skill(<name>)` entries, even in
    # a channel with skills disabled.
    always_skills: tuple[str, ...] = ()

    dropped_line_heads: tuple[str, ...] = ()

    # When True, a reply carrying no `[[RECIPIENT:...]]` tag is held while the
    # tag alone is re-asked once with no tools; still none, and the turn ends
    # silent so the wrong person never receives a reply the model never
    # addressed.
    require_recipient: bool = True

    # Two-stage MCP routing: picks the MCP server groups attached to a turn from the
    # request text. Shape and fallback semantics are in core/mcp_routing.py. None
    # attaches every server.
    mcp_routing: Mapping[str, Any] | None = field(default=None, hash=False, compare=False)

    # Context reset threshold. When the last turn's per-call context tokens
    # (input + cache_read + cache_creation) reach this, the next request starts a new
    # session and re-reads the thread history. 0 or less turns it off.
    context_reset_tokens: int = 0

    # Per-turn token warning: a turn whose token sum (input + cache_read +
    # cache_creation + output) reaches this logs a warning. 0 or less turns it off.
    # It never truncates the answer.
    turn_token_warn: int = 0

    # When on, work turns of tiers that can use Agent (owner, operator, delegate) get
    # FLOW_NOTE and the plan_gate hook. Off removes the guidance and the hook together.
    plan_flow: bool = True
    # Above 0 turns on the planner subagent flow (guard/plan_start, plan_gate) on turns
    # that can delegate; other turns run without a plan. 0 or less turns off only
    # those hooks. Passed as PLAN_GATE.
    plan_gate_responses: int = 3
    # When on, the plan call also writes the request reading, assumed inputs, ack and
    # checks to the plan file and the request row. Record only; model input is
    # unchanged. Passed as SCA_PLAN_INTAKE.
    plan_intake: bool = False
    # Input refinement before planning. "" is off (so is any value but "combined");
    # "combined" has the planner refine first. Passed as SCA_PLAN_REFINE.
    plan_refine: str = ""
    # With plan_intake, plan injection also carries expected result, assumptions and
    # checks (short plans included). This changes model input. Passed as
    # SCA_PLAN_INTAKE_INJECT.
    plan_intake_inject: bool = False
    # When on, the Stop hook compares the plan's checks with the turn result. Needs
    # plan_intake. Passed as SCA_PLAN_INTAKE_CHECK.
    plan_intake_check: bool = False
    # 2 makes the plan call write inputs (kind classification) and output (shape and
    # items) instead of assumed/missing/expected_output/checks. Needs plan_intake.
    # Passed as SCA_PLAN_INTAKE_SCHEMA=2; 1 passes nothing.
    plan_intake_schema: int = 1
    # The Stop hook compares a v2 plan's expected output with the answer. "" is off,
    # "record" judges in a separate process and only records, "block" judges inline
    # and blocks once. Needs plan_intake. Passed as SCA_PLAN_OUTPUT_CHECK.
    plan_output_check: str = ""
    # When on, the plan call receives the skill and tool lists, builds small ordered
    # steps and writes them to the step ledger (guard/plan_steps). A step needing
    # approval stays blocked until the next owner turn approves. Passed as
    # SCA_PLAN_STEPS and SCA_PLAN_SKILLS.
    plan_steps: bool = False
    # When on, a delegating turn on the plan flow gets one ack in the thread while the engine runs.
    # The plan's own ack needs plan_intake too; its trigger is elapsed time since the request began,
    # and 0 seconds posts as soon as the plan arrives.
    intake_ack: bool = False
    intake_ack_after_sec: float = 0
    # When on, a turn that posts an intake ack asks the claude main model for an `ACK:` line
    # before its first tool call and posts that line, ahead of the plan's ack. Needs intake_ack.
    main_ack: bool = False
    # When on, the bot starts the planner (a one-shot haiku call) as soon as a delegating claude turn
    # begins, and the hooks hand the finished plan to the main instead of a serial planner call.
    # Needs plan_flow. Passed as SCA_PLAN_PRESTART.
    plan_prestart: bool = False
    # Off: a worker call does not wait for a running prestarted planner, and the plan reaches the
    # main with a worker result instead. Passed as SCA_PLAN_NOWAIT=1.
    plan_prestart_wait: bool = True
    # --effort of the planner call, prestart and serial alike. "" leaves the CLI default, as does
    # any value outside auth/policy.EFFORT_LEVELS. Passed as SCA_PLAN_EFFORT.
    plan_effort: str = ""
    # Opens the planner's lite type to the real path. Off keeps the judgment as a shadow record
    # only (guard/lite). Passed as SCA_LITE_OPEN.
    lite_open: bool = False
    # On: an owner turn that asks for one value change in an allowlisted config file (channels.json)
    # runs the main directly, without workers or a model review (guard/lite_change). Off restores
    # the old path. Independent of lite_open.
    lite_change_open: bool = True
    # An owner DM that is only a greeting is answered by one short tool-less haiku call, without the
    # engine session, planner, retrieval or model review (core/greeting). A failed call takes the usual path.
    greeting_fast_path: bool = True
    # On an owner or delegated turn that has workers, the main runs lookups itself, several in one response,
    # and keeps workers for long or wide work (guard/main_direct). Off sends every call to a worker.
    main_direct_reads: bool = True
    # Workflow ids of the rule router (routing/workflow_router) that branch the turn onto an existing
    # path (routing/route_activation). Empty keeps the router record-only.
    route_active: tuple[str, ...] = ()
    # The ingress process posts the first reply from its own haiku call right after the request
    # is stored (core/fast_ack); the planner and main acks stay as the fallback. Needs
    # intake_ack, which decides the requests it applies to.
    fast_ack: bool = False
    # Seconds before that call is killed and the request is left to the other ack sources.
    fast_ack_timeout_sec: float = 6.0
    # A request whose text (mentions removed) is shorter than this many characters gets no fast
    # ack, so the haiku call is not made. 0 asks for an ack on every request.
    fast_ack_min_chars: int = 20

    # A message from the owner or a trusted delegate bot that arrives while a turn runs
    # is handed to that turn at its next tool call (docs/mid-turn-steering.md).
    mid_turn_steering: bool = True

    #: The restart supervisor writes an apply-request itself when the install
    #: checkout's HEAD moves on main with a clean tree.
    supervisor_auto_apply: bool = True
    #: How long that request waits for the worker to have no running job.
    #: Past it the request is written anyway, so a busy bot still updates.
    restart_idle_max_wait_sec: float = 600
    #: After a restart onto a commit not checked before, the supervisor runs one short
    #: request through the sim path and adds a warning line to the restart report when it
    #: fails. One engine call per deploy. Read when the supervisor starts.
    post_deploy_canary: bool = False
    #: Seconds before that request is killed. The supervisor waits this long before it reports.
    post_deploy_canary_timeout_sec: float = 120.0
    #: Model of that request; a name the primary engine accepts (the default is a claude alias).
    #: Empty keeps the profile's model.
    post_deploy_canary_model: str = "haiku"
    #: Development checkout the deploy script pushes from. The supervisor reads
    #: its branch HEAD to tell a restart report that the install checkout is
    #: behind what has been committed. Empty leaves the comparison out.
    dev_checkout_dir: str = ""

    workflows_enabled: bool = False

    #: Secure input (slack/secure_input.py). When on, accepts interactive requests
    #: (buttons, modals) and stores the value the owner types in the modal in the
    #: keychain without leaving it in chat.
    secure_input: bool = False

    #: Button hooks (slack/action_hooks.py). When on, a click on a button whose
    #: action_id starts with `hook:` runs the matching script in <state_dir>/actions.
    action_hooks: bool = False

    #: Retrieval excerpts in the request header of OWNER_TRUSTED turns. Keys:
    #: enabled (default false), max_bytes, top_k, min_score. The running bot
    #: re-reads this block from the profile file every turn.
    retrieval: Mapping[str, Any] = field(default_factory=dict, hash=False, compare=False)

    #: Paths macOS does not gate, so the scan guard lets a direct open or a recursive
    #: scan rooted there through. Passed to the hooks as SCA_TCC_EXEMPT_PATHS.
    tcc_exempt_paths: tuple[str, ...] = ()

    #: File holding the Claude subscription token (absolute path, mode 600, owner = the bot's
    #: user). Its content becomes CLAUDE_CODE_OAUTH_TOKEN in the engine environment only.
    #: Empty falls back to the CLAUDE_CODE_OAUTH_TOKEN_FILE environment variable.
    claude_oauth_token_file: str = ""

    #: Linux only, and only when the bot runs as root: the user the engine child and its
    #: tools run as, so they cannot open the bot's credentials file. Empty keeps the
    #: bot's own user. The user needs access to the engine home, the workdir and the state tmp.
    engine_run_as: str = ""

    #: What the payment guards protect, by name; the repo names none (guard/payment_config).
    #: Keys: protected_paths, protected_keychain_services, gated_commands, env_override_names,
    #: command_state_markers, order_keys. Empty protects nothing by name. Passed to the hooks
    #: as JSON in the engine environment; read when the bot starts.
    payment_guard: Mapping[str, Any] = field(default_factory=dict, hash=False, compare=False)

    def retrieval_config(self) -> RetrievalConfig:
        return retrieval_config_from(self.retrieval)

    def override(self, values: Mapping[str, Any]) -> RuntimeSettings:
        """Overrides only the fields present in `values`; unknown keys are
        ignored. Set-typed fields get converted, since JSON has no set
        literal and would otherwise arrive as a list.
        """
        known = set(self.__dataclass_fields__)
        taken = {k: v for k, v in values.items() if k in known}
        for key, value in taken.items():
            current = getattr(self, key)
            if isinstance(current, frozenset) and not isinstance(value, frozenset):
                taken[key] = frozenset(value)
            elif isinstance(current, tuple) and not isinstance(value, tuple):
                taken[key] = tuple(value)
        return replace(self, **taken)
