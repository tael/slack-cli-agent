"""Builds a RequestPipeline on stubs, with the fakes its tests share.

The real behaviour of each dependency is verified in its own test module.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from pipeline_fakes import FakeEngineRunner, FakeReactions, FakeTranscriptBuilder
from pipeline_kwargs import route_pipeline_kwargs

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.pipeline import RequestPipeline
from slack_cli_agent.engine.base import (
    NO_DETAIL,
    Engine,
    EngineRequest,
    EngineResponse,
    FailureDetail,
    Usage,
)
from slack_cli_agent.engine.runner import DirectInvoker
from slack_cli_agent.guard.base import GuardContext, GuardResult, OutputGuard, RerunRequest
from slack_cli_agent.guard.pipeline import GuardPipeline
from slack_cli_agent.reliability.watchresult import WatchResultReader
from slack_cli_agent.render.splitter import extract_csv_blocks
from slack_cli_agent.session.manager import SessionManager
from slack_cli_agent.session.ports import SessionKey, SessionRecord
from slack_cli_agent.slack.publisher import PostReceipt


class FakeAccessPolicy:
    def __init__(self, owner_user_id: str = "UOWNER") -> None:
        self._owner_user_id = owner_user_id
        self.disclose_channels: set[str] = set()

    def principal_for(self, channel: str, user: str, message_ts: str = "", bot_id: str = "") -> Principal:
        trust = TrustLevel.OWNER if user == self._owner_user_id else TrustLevel.GENERAL
        return Principal(
            user_id=user, channel=channel, trust=trust,
            is_direct_message=channel.startswith("D"),
        )

    def model_for(self, principal: Principal) -> str:
        return "model-owner" if principal.trust is TrustLevel.OWNER else "model-general"

    def effort_for(self, principal: Principal, prompt: str) -> str:
        return "medium"

    def is_full_authority(self, principal: Principal) -> bool:
        return principal.trust is TrustLevel.OWNER and principal.is_direct_message

    def may_disclose_mechanism(self, principal: Principal) -> bool:
        return self.is_full_authority(principal) or principal.channel in self.disclose_channels


class FakeComposer:
    def __init__(self) -> None:
        self.contexts: list[Any] = []

    def compose(self, ctx: Any) -> str:
        self.contexts.append(ctx)
        return "시스템 프롬프트"

    def compose_with_report(self, ctx: Any) -> tuple[str, Any]:
        """Same entry point as the real composer; this is the one the pipeline calls."""
        from slack_cli_agent.prompt.composer import PromptBudgetReport

        text = self.compose(ctx)
        return text, PromptBudgetReport(
            budget_bytes=None,
            bytes_before=len(text.encode("utf-8")),
            bytes_after=len(text.encode("utf-8")),
            omitted_document_count=0,
            omitted_document_bytes=0,
        )


class FakeChannels:
    def __init__(self, configs: dict[str, ChannelConfig] | None = None) -> None:
        self._configs = configs or {}

    def get(self, channel_id: str) -> ChannelConfig | None:
        return self._configs.get(channel_id)


class InMemorySessionStore:
    """Minimal SessionStore stub; the contract itself is verified in test_session.py."""

    def __init__(self) -> None:
        self._data: dict[tuple[str, str], SessionRecord] = {}

    def get(self, key: SessionKey) -> SessionRecord | None:
        return self._data.get((key.scope, key.key))

    def put(self, record: SessionRecord) -> None:
        self._data[(record.scope, record.key)] = record

    def touch(self, key: SessionKey, seen_ts: str) -> None:
        record = self._data.get((key.scope, key.key))
        if record is not None:
            self._data[(key.scope, key.key)] = replace(record, last_seen_ts=seen_ts)

    def reassign_session_id(
        self, key: SessionKey, expected_session_id: str, engine: str,
        actual_session_id: str, now: float,
    ) -> bool:
        record = self._data.get((key.scope, key.key))
        if record is None or record.session_id != expected_session_id or record.engine != engine:
            return False
        self._data[(key.scope, key.key)] = replace(
            record, session_id=actual_session_id, updated_at=now
        )
        return True

    def expire(self, before: float) -> int:
        return 0


class FakeEngine(Engine):
    """Minimal Engine implementation; build_command/parse are unused here because
    FakeEngineRunner answers with canned responses.
    """

    name = "fake-engine"

    def __init__(self) -> None:
        pass

    def build_command(self, request: EngineRequest) -> list[str]:
        raise NotImplementedError

    def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
        raise NotImplementedError

    subagents = False
    advisor = "claude-fable-5-2"

    def has_subagents(self) -> bool:
        return self.subagents

    def advisor_model(self) -> str:
        return self.advisor if self.subagents else ""

    def new_session_id(self) -> str:
        return "engine-new-session"

    def detect_usage_limit(self, response: EngineResponse):
        return None


class FakePublisher:
    def __init__(
        self,
        posted_ts: str = "1700000000.000001",
        message_ts: tuple[str, ...] = ("1700000000.000900",),
    ) -> None:
        # posted_ts is the thread parent the real MessagePublisher.post hands
        # back; message_ts is what each chunk actually got. They differ in a
        # thread.
        self._posted_ts = posted_ts
        self._message_ts = message_ts
        self.posted: list[dict[str, Any]] = []
        self.updated: list[dict[str, Any]] = []
        self.deleted: list[tuple[str, str]] = []

    def delete(self, channel: str, ts: str) -> None:
        self.deleted.append((channel, ts))

    def apply_elapsed_model_line(self, body: str, model: str, rich: bool) -> str:
        return body

    def update(self, channel: str, ts: str, text: str, rich: bool) -> list[str]:
        self.updated.append({"channel": channel, "ts": ts, "text": text, "rich": rich})
        return []

    def post(
        self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False
    ) -> str | None:
        self.posted.append({
            "channel": channel, "thread_ts": thread_ts, "text": text,
            "rich": rich, "flat": flat,
        })
        return self._posted_ts

    def post_receipt(
        self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False
    ) -> PostReceipt | None:
        parent = self.post(channel, thread_ts, text, rich, flat=flat)
        if not parent:
            return None
        # The real publisher pulls ```csv blocks out before posting; the
        # receipt carries the text that actually went up.
        posted_body, _ = extract_csv_blocks(text)
        return PostReceipt(parent_ts=parent, message_ts=self._message_ts, body=posted_body)


class FakeAuditLog:
    """Rejects a field the real AuditLog could not write.

    The real one writes one JSON line per request, so a value json cannot encode
    drops the whole record. No `default=` fallback on purpose: this is the
    assertion, not the production writer.
    """

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []
        self.incidents: list[dict[str, Any]] = []

    def record_request(self, **fields: Any) -> None:
        json.dumps(fields, ensure_ascii=False)
        self.records.append(fields)

    def record(self, kind: str, **fields: Any) -> None:
        json.dumps(fields, ensure_ascii=False)
        self.incidents.append({"kind": str(kind), **fields})


class FakeAwaiting:
    """Stub; the real contract is `session.awaiting.AwaitingPort`."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bool]] = []

    def set_awaiting(self, channel: str, thread_ts: str, waiting: bool) -> None:
        self.calls.append((channel, thread_ts, waiting))

    def is_awaiting(self, channel: str, thread_ts: str) -> bool:
        return any(c == (channel, thread_ts, True) for c in self.calls)


class _RequestsRerunOnce(OutputGuard):
    """Requests a rerun only while not already a rewrite retry, like the real guard's
    loop guard in watch.py.
    """

    name = "requests_rerun_once"

    def apply(self, body: str, ctx: GuardContext) -> GuardResult:
        if ctx.is_rewrite_retry:
            return GuardResult(body=body, changed=False)
        return GuardResult(
            body=body, changed=False,
            rerun=RerunRequest(reason="다시 써야 한다", rewrite_prompt="다시 써라", guard_name=self.name),
        )


def build_pipeline(
    *,
    responses: list[EngineResponse],
    channels: dict[str, ChannelConfig] | Any = None,
    guards: list[OutputGuard] | None = None,
    composer: Any = None,
    publisher: FakePublisher | None = None,
    reactions: FakeReactions | None = None,
    audit: FakeAuditLog | None = None,
    sessions: SessionManager | None = None,
    tmp_path: Path | None = None,
    name_resolver: Any = None,
    asker_is_bot: Any = None,
    require_recipient: bool = False,
    owner_elapsed_footer: bool = False,
    mention_table: Any = None,
    slow_reporter: Any = None,
    participants: Any = None,
    linked_threads: Any = None,
    late_addendum: Any = None,
    origin_alive: Any = None,
    tool_post_merger: Any = None,
    generated_images: Any = None,
    upload_outbox: Any = None,
    consumption: Any = None,
    watch_queue: Any = None,
    response_archive: Any = None,
    tool_policy: Any = None,
    readable_dirs: tuple[Path, ...] = (),
    now: Any = None,
    new_run_id: Any = None,
    awaiting: Any = None,
    default_workdir: Path | None = None,
    light_workdir: Path | None = None,
    transcriber: Any = None,
    thread_files: Any = None,
    delegation_recorder: Any = None,
    request_timing: Any = None,
    post_corrector: Any = None,
    figurative_env: Any = None,
    blocked_selfheal: Any = None,
):
    access = FakeAccessPolicy()
    transcript = FakeTranscriptBuilder()
    comp = composer if composer is not None else FakeComposer()
    session_id_counter = iter(f"session-{i}" for i in range(1, 100))
    session_manager = sessions or SessionManager(
        InMemorySessionStore(), RuntimeSettings(), now=lambda: 1000.0,
        new_session_id=lambda: next(session_id_counter),
    )
    engine = FakeEngine()
    runner = FakeEngineRunner(responses)
    guard_pipeline = GuardPipeline(guards or [])
    pub = publisher or FakePublisher()
    audit_log = audit or FakeAuditLog()
    ch = channels if channels is not None and not isinstance(channels, dict) else FakeChannels(channels or {})
    reacts = reactions if reactions is not None else FakeReactions()

    extra_kwargs: dict[str, Any] = {}
    if name_resolver is not None:
        extra_kwargs["name_resolver"] = name_resolver
    if asker_is_bot is not None:
        extra_kwargs["asker_is_bot"] = asker_is_bot
    if require_recipient:
        extra_kwargs["require_recipient"] = require_recipient
    if owner_elapsed_footer:
        extra_kwargs["owner_elapsed_footer"] = owner_elapsed_footer
    if mention_table is not None:
        extra_kwargs["mention_table"] = mention_table
    if slow_reporter is not None:
        extra_kwargs["slow_reporter"] = slow_reporter
    if participants is not None:
        extra_kwargs["participants"] = participants
    if linked_threads is not None:
        extra_kwargs["linked_threads"] = linked_threads
    if late_addendum is not None:
        extra_kwargs["late_addendum"] = late_addendum
    if origin_alive is not None:
        extra_kwargs["origin_alive"] = origin_alive
    if tool_post_merger is not None:
        extra_kwargs["tool_post_merger"] = tool_post_merger
    if generated_images is not None:
        extra_kwargs["generated_images"] = generated_images
        extra_kwargs["upload_outbox"] = upload_outbox
    if consumption is not None:
        extra_kwargs["consumption"] = consumption
    if watch_queue is not None:
        extra_kwargs["watch_queue"] = watch_queue
    if response_archive is not None:
        extra_kwargs["response_archive"] = response_archive
    if tool_policy is not None:
        extra_kwargs["tool_policy"] = tool_policy
    if readable_dirs:
        extra_kwargs["readable_dirs"] = readable_dirs
    if now is not None:
        extra_kwargs["now"] = now
    if new_run_id is not None:
        extra_kwargs["new_run_id"] = new_run_id
    if awaiting is not None:
        extra_kwargs["awaiting"] = awaiting
    if light_workdir is not None:
        extra_kwargs["light_workdir"] = light_workdir
    if transcriber is not None:
        extra_kwargs["transcriber"] = transcriber
    extra_kwargs["thread_files"] = thread_files
    if delegation_recorder is not None:
        extra_kwargs["delegation_recorder"] = delegation_recorder
    if request_timing is not None:
        extra_kwargs["request_timing"] = request_timing
    if post_corrector is not None:
        extra_kwargs["post_corrector"] = post_corrector
        extra_kwargs["spawn"] = lambda fn: fn()
    if figurative_env is not None:
        extra_kwargs["figurative_env"] = figurative_env
    if blocked_selfheal is not None:
        extra_kwargs["blocked_selfheal"] = blocked_selfheal
        extra_kwargs["spawn"] = lambda fn: fn()
    extra_kwargs.setdefault("watch_results", WatchResultReader((tmp_path or Path("/tmp")) / ".watch-out"))

    pipeline = RequestPipeline(**route_pipeline_kwargs(dict(
        access_policy=access, transcript_builder=transcript, prompt_composer=comp,
        session_manager=session_manager, engine=engine, invoker=DirectInvoker(runner, engine),
        guard_pipeline=guard_pipeline, publisher=pub, audit=audit_log, channels=ch,
        default_workdir=(default_workdir or tmp_path or Path("/tmp")), owner_user_id="UOWNER",
        reactions=reacts, **extra_kwargs,
    )))
    return pipeline, {
        "access": access, "transcript": transcript, "composer": comp,
        "sessions": session_manager, "runner": runner, "publisher": pub,
        "audit": audit_log, "reactions": reacts, "watch_queue": watch_queue,
        "watch_results": extra_kwargs["watch_results"],
    }


def make_ctx(**overrides: Any) -> RequestContext:
    base: dict[str, Any] = {"channel": "C1", "user": "U1", "ts": "1700000001.000100",
            "thread_ts": "1700000001.000100", "text": "안녕"}
    base.update(overrides)
    return RequestContext(**base)


def ok_response(body: str = "답변입니다", session_id: str = "sess-1") -> EngineResponse:
    return EngineResponse(
        ok=True, body=body, session_id=session_id, model_actual="model-general",
        elapsed=1.5, turns=1, usage=Usage(input_tokens=10, output_tokens=20),
    )


def fail_response(
    reason: str = "nonzero_exit",
    detail: FailureDetail = NO_DETAIL,
    *,
    body: str = "실패",
    user_facing: bool = False,
) -> EngineResponse:
    return EngineResponse(
        ok=False, body=body, session_id=None, model_actual=None,
        elapsed=0.5, turns=None, usage=None, failure_reason=reason, failure_detail=detail,
        user_facing=user_facing,
    )


class FakeLateAddendum:

    def __init__(self, addendum: str = "", *absorbed: str) -> None:
        self.addendum = addendum
        self.absorbed = absorbed
        self.calls: list[tuple[str, str, str, str]] = []

    def check(self, channel: str, thread_ts: str, ts, scope: str = "thread"):
        self.calls.append((channel, thread_ts, str(ts), scope))
        return self.addendum, self.absorbed


class FakeQuestionLiveness:
    """Canned liveness of the question (True alive, False deleted, None unknown)."""

    def __init__(self, verdict: bool | None) -> None:
        self.verdict = verdict
        self.calls: list[tuple[str, str]] = []

    def alive(self, channel: str, ts: str) -> bool | None:
        self.calls.append((channel, ts))
        return self.verdict


class FakeToolPostMerge:
    def __init__(self, merged_ts: str | None) -> None:
        self.merged_ts = merged_ts
        self.calls: list[tuple] = []

    def merge(self, channel, thread_ts, since, body, rich):
        self.calls.append((channel, thread_ts, since, body, rich))
        return self.merged_ts


class FakeWatchQueue:
    """Stub that only records enqueues; the real contract is
    `reliability.watchjobs.WatchJobPort`.
    """

    def __init__(self, fail: bool = False) -> None:
        self.enqueued: list[dict[str, Any]] = []
        self.closed: list[tuple[str, str]] = []
        self._fail = fail

    def enqueue(
        self,
        channel: str,
        thread_ts: str,
        condition: str,
        msg_ts: str = "",
        trust: TrustLevel = TrustLevel.GENERAL,
        extra: Any = None,
        workdir: str = "",
        run_id: str = "",
        due_at: float | None = None,
    ) -> int:
        if self._fail:
            raise RuntimeError("등록 실패")
        self.enqueued.append({
            "channel": channel, "thread_ts": thread_ts, "condition": condition,
            "msg_ts": msg_ts, "trust": trust, "extra": extra,
            "workdir": workdir, "run_id": run_id, "due_at": due_at,
        })
        return len(self.enqueued)

    def close_thread(self, channel: str, thread_ts: str) -> list[str]:
        self.closed.append((channel, thread_ts))
        return ["1700000005.000500"]


class FakeResponseArchive:

    def __init__(self, fail: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self._fail = fail

    def record(self, **fields: Any) -> Path:
        self.calls.append(fields)
        if self._fail:
            raise OSError("기록 디렉터리에 쓸 수 없다")
        return Path("/tmp/archive.md")


class _tool_policy:
    def __init__(self, tools: tuple[str, ...]) -> None:
        self._tools = tools

    def tool_list_for(
        self, principal: Any, *, prompt: str, skills_enabled: bool, asker_is_bot: bool = False
    ) -> tuple[str, ...]:
        return self._tools

    def lookups_for(self, principal: Any, *, asker_is_bot: bool = False) -> tuple[str, ...]:
        return ()
