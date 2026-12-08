"""Runtime constants."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from ..prompt.composer import DEFAULT_SYSTEM_PROMPT_BUDGET_BYTES
from ..prompt.retrieval import RetrievalConfig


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

    return replace(
        base,
        enabled=block.get("enabled") is True,
        max_bytes=number("max_bytes", base.max_bytes, int),
        top_k=number("top_k", base.top_k, int),
        min_score=number("min_score", base.min_score, float),
    )


@dataclass(frozen=True)
class RuntimeSettings:
    request_timeout_sec: float = 900
    slow_report_sec: float = 800
    review_slow_report_sec: float = 800
    # Catches wall-clock vs. monotonic clock drift.
    sleep_gap_suspect_sec: float = 30
    max_concurrent: int = 10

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
    linked_thread_max: int = 3
    #: 링크된 스레드 노트 전체의 글자 상한. 링크 하나의 본문은
    #: history_max_chars 로 잘리지만 노트 합계에는 따로 상한이 없다. 0 이하는 끈다.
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
    watch_job_max_checks: int = 48
    #: Must stay above watch_job_max_age_sec: a job still in the queue needs
    #: its result file.
    watch_result_retain_sec: float = 48 * 3600
    watch_result_cleanup_interval_sec: float = 3600

    roster_refresh_sec: float = 12 * 3600
    #: 명부에 넣을 계정 핸들이 맞아야 하는 정규식. 빈 문자열이면 형식을 안 본다.
    roster_handle_pattern: str = r"\."

    owner_only_audit_interval_sec: float = 6 * 3600

    usage_check_interval_sec: float = 3600
    usage_check_timeout_sec: float = 60

    service_watch_interval_sec: float = 300

    late_rewrite_min_ratio: float = 0.6
    late_rewrite_min_chars: int = 200

    #: 미완 항목 장부(guard/pending_ledger). 켜면 소유자 턴의 답이 남긴 일을
    #: 적어 두고 다음 턴 앞에 되돌려 주며, 그 항목을 건드리지 않고 끝나는 턴을
    #: 막는다. 끄면 그 사슬만 빠지고 같은 턴 안의 미룸·남김 차단은 그대로다.
    pending_ledger: bool = True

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
    #: Claude Code's default instructions.
    system_prompt_split: bool = False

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

    #: Langfuse 로 턴을 보내는 훅 실행 파일 경로. 빈 값이면 꺼짐이고, 값이 있고
    #: 파일이 있으면 Stop·SessionEnd 에 붙는다.
    langfuse_hook: str = ""

    progress_tick_sec: float = 3
    progress_idle_sec: float = 45

    # Stall detection fires at 3x the heartbeat interval.
    heartbeat_interval_sec: float = 5
    heartbeat_stale_sec: float = 15
    #: 턴 경과가 이 값(초)을 넘으면 스레드에 "처리 중" 안내를 처음 게시한다.
    #: 0 이면 끈다.
    long_turn_notice_sec: float = 150
    #: 첫 안내 이후 이 간격(초)마다 다시 게시한다. 0 이면 1회만.
    long_turn_notice_repeat_sec: float = 300
    #: 같은 스레드에 "앞 요청 처리 중" 안내를 다시 게시하기까지의 최소 간격(초).
    busy_notice_cooldown_sec: float = 300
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
    #: 끝난 연결 세대를 남겨 두는 기간. 캐치업 유예보다 길어야 한다 -- 세대를
    #: 지우면 그 구간의 공백을 회수할 근거가 사라진다.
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

    # MCP 2단계 라우팅. 요청 문장으로 이 턴에 붙일 MCP 서버 묶음을 고른다.
    # {"always": [...], "groups": {이름: {"when": [키워드 또는 "re:정규식"],
    # "servers": [...]}}, "fallback": "all"}. 없으면 전부 붙인다.
    mcp_routing: Mapping[str, Any] | None = field(default=None, hash=False, compare=False)

    # 컨텍스트 임계 리셋. 세션 마지막 턴의 호출당 컨텍스트 토큰
    # (input + cache_read + cache_creation) 이 이 값 이상이면 다음 요청은 새
    # 세션으로 시작하고 스레드 기록을 다시 읽어 이어 간다. 0 이하는 끈다.
    context_reset_tokens: int = 0

    # 턴 토큰 경고. 한 턴의 토큰 합(input + cache_read + cache_creation +
    # output)이 이 값 이상이면 로그에 경고를 남긴다. 0 이하는 끈다. 답을
    # 끊지는 않는다.
    turn_token_warn: int = 0

    # True 면 Agent 가 열린 티어(소유자, 운영자, 위임)의 작업 턴에 FLOW_NOTE 를
    # 넣고 plan_gate 훅을 켠다. false 면 지침과 훅이 함께 꺼진다.
    plan_flow: bool = True
    # 0 보다 크면 엔진 계획 호출(guard/plan_start)과 계획 주입(plan_gate)을 켠다.
    # 0 이하는 두 훅만 끈다. 엔진에는 PLAN_GATE 로 넘어간다.
    plan_gate_responses: int = 3
    # True 면 계획 호출이 요청 해석·추정한 인풋·ack·확인 기준도 계획 파일에
    # 적고 request 행에 남긴다. 기록 전용이라 모델 입력은 그대로다.
    # 엔진에는 SCA_PLAN_INTAKE 로 넘어간다.
    plan_intake: bool = False
    # 계획 앞 입력 정제. "" 꺼짐, "separate" 계획 앞에 도구 없는 호출 한 번,
    # "combined" 계획 호출이 먼저 정제. 엔진에는 SCA_PLAN_REFINE 로 넘어간다.
    plan_refine: str = ""
    # True 면 plan_intake 와 함께일 때 계획 주입에 기대 결과·가정·확인 기준도
    # 싣는다(짧은 계획 포함). 모델 입력이 바뀐다. SCA_PLAN_INTAKE_INJECT 로 넘어간다.
    plan_intake_inject: bool = False
    # True 면 Stop 훅이 계획의 확인 기준(checks)과 이번 턴 결과를 대조한다. plan_intake 가 켜져
    # 있어야 효과가 있다. 엔진에는 SCA_PLAN_INTAKE_CHECK 로 넘어간다.
    plan_intake_check: bool = False
    # 2 면 계획 호출이 assumed/missing/expected_output/checks 대신 inputs(kind 분류)와
    # output(형태·항목)을 적는다. plan_intake 가 켜져 있어야 효과가 있다. 엔진에는
    # SCA_PLAN_INTAKE_SCHEMA=2 로 넘어간다. 1 이면 넘기지 않는다.
    plan_intake_schema: int = 1
    # v2 계획(output 있음)의 기대 결과와 답을 Stop 훅이 대조한다. "" 꺼짐, "record" 분리
    # 프로세스가 판정해 기록만, "block" 인라인 판정 후 한 번 차단. plan_intake 가 켜져
    # 있어야 한다. 엔진에는 SCA_PLAN_OUTPUT_CHECK 로 넘어간다.
    plan_output_check: str = ""
    # True 면 계획 호출이 스킬·도구 목록을 받아 작고 순서 있는 단계(steps)를 세우고 단계 장부
    # (guard/plan_steps)에 쓴다. 승인 필요 단계는 다음 소유자 턴의 승인 전까지 막힌다.
    # 엔진에는 SCA_PLAN_STEPS, SCA_PLAN_SKILLS 로 넘어간다.
    plan_steps: bool = False
    # True 면 엔진이 도는 중 계획의 ack 를 스레드에 한 번 게시한다. 게시 기준은
    # 계획의 type 예측이 아니라 요청 시작 후 경과 시간이다. plan_intake 가
    # 켜져 있어야 동작한다. 0 초면 계획이 도착하면 바로 게시한다.
    intake_ack: bool = False
    intake_ack_after_sec: float = 0

    #: The restart supervisor writes an apply-request itself when the install
    #: checkout's HEAD moves on main with a clean tree.
    supervisor_auto_apply: bool = True
    #: How long that request waits for the worker to have no running job.
    #: Past it the request is written anyway, so a busy bot still updates.
    restart_idle_max_wait_sec: float = 600

    workflows_enabled: bool = False

    #: 보안 입력(slack/secure_input.py). True 면 interactive 요청(버튼·모달)을
    #: 받아 소유자가 모달에 입력한 값을 채팅에 남기지 않고 키체인에 저장한다.
    secure_input: bool = False

    #: Retrieval excerpts in the request header of OWNER_TRUSTED turns. Keys:
    #: enabled (default false), max_bytes, top_k, min_score. The running bot
    #: re-reads this block from the profile file every turn.
    retrieval: Mapping[str, Any] = field(default_factory=dict, hash=False, compare=False)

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
