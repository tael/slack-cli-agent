"""Bot stages (audit stage_sec) as spans on the turn's Langfuse trace.

The Langfuse hook runs inside the engine process, so its turn span ends at the
last transcript row and knows nothing of the handler's own stages or of the
post. After the post this module finds that turn span in the trace store, adds
one child span per stage over the OTLP endpoint, and moves the turn span's end
to the post time.

The turn span is found by its start: the hook backdates it to the request
receipt time the bot passes in SCA_REQUEST_RECEIVED_AT, so the same instant
identifies it without sharing a trace id. A turn span exports once and a
resend replaces the whole stored row (the ClickHouse table is a
ReplacingMergeTree keyed by event time), so a minimal resend would blank the
hook's input and metadata. The end is therefore moved with a mutation on the
two event tables through the same query command the slow report uses.

Everything runs off the request thread and fails open: a Langfuse that is down,
slow or missing costs the turn nothing.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import subprocess
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .langfuse_trace import DEFAULT_QUERY_COMMAND

if TYPE_CHECKING:
    from ..config.settings import RuntimeSettings

log = logging.getLogger(__name__)

ROOT_SPAN_NAME = "Conversational Turn"
STAGE_SPAN_PREFIX = "bot."
TOTAL_KEY = "total_sec"
DEFAULT_BASE_URL = "http://localhost:3100"
OTLP_PATH = "/api/public/otel/v1/traces"

#: The hook rounds the received time through a float datetime; the match window
#: only has to cover that and the audit value's three decimals.
_START_MATCH_MS = 20
_HTTP_TIMEOUT_SEC = 10
_EVENT_TABLES = ("events_core", "events_full")

_PROJECT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TRACE_ID = re.compile(r"[0-9a-f]{32}")
_SPAN_ID = re.compile(r"[0-9a-f]{16}")

HttpPost = Callable[[str, Mapping[str, str], dict[str, Any]], None]


def build_stage_spans(
    trace_id: str,
    root_span_id: str,
    start_epoch: float,
    stage_sec: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """One OTLP span per stage, laid end to end from the request start.

    Span ids derive from the trace and stage name so a resend replaces the
    stored span instead of adding a second one.
    """
    spans: list[dict[str, Any]] = []
    cursor = start_epoch
    for name, raw in stage_sec.items():
        if name == TOTAL_KEY:
            continue
        try:
            seconds = max(0.0, float(raw))
        except (TypeError, ValueError):
            continue
        begin, cursor = cursor, cursor + seconds
        digest = hashlib.sha256(f"{trace_id}:stage:{name}".encode()).hexdigest()
        spans.append(
            {
                "traceId": trace_id,
                "spanId": digest[:16],
                "parentSpanId": root_span_id,
                "name": f"{STAGE_SPAN_PREFIX}{name}",
                "kind": 1,
                "startTimeUnixNano": str(int(begin * 1e9)),
                "endTimeUnixNano": str(int(cursor * 1e9)),
                "attributes": [
                    {"key": "langfuse.observation.type", "value": {"stringValue": "span"}},
                    {"key": "langfuse.observation.metadata.source", "value": {"stringValue": "stage_sec"}},
                ],
            }
        )
    return spans


def stage_end_epoch(start_epoch: float, stage_sec: Mapping[str, Any]) -> float:
    return start_epoch + float(stage_sec.get(TOTAL_KEY) or 0.0)


def _read_env_file(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in Path(path).expanduser().read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key and not key.startswith("#"):
            values[key.strip()] = value.strip().strip("'\"")
    return values


def _http_post(url: str, headers: Mapping[str, str], body: dict[str, Any]) -> None:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers=dict(headers),
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT_SEC):
        pass


def _spawn_daemon(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name="langfuse-stage-spans", daemon=True).start()


class StageSpanPublisher:
    def __init__(
        self,
        *,
        enabled: bool,
        env_file: str,
        query_command: Sequence[str],
        query_timeout_sec: float = 10.0,
        find_timeout_sec: float = 60.0,
        poll_sec: float = 2.0,
        run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        http_post: HttpPost = _http_post,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        spawn: Callable[[Callable[[], None]], None] = _spawn_daemon,
    ) -> None:
        self._enabled = enabled
        self._env_file = env_file
        self._query_command = tuple(query_command)
        self._query_timeout_sec = query_timeout_sec
        self._find_timeout_sec = find_timeout_sec
        self._poll_sec = poll_sec
        self._run = run
        self._http_post = http_post
        self._sleep = sleep
        self._monotonic = monotonic
        self._spawn = spawn

    @classmethod
    def from_settings(cls, settings: RuntimeSettings) -> StageSpanPublisher | None:
        if not (settings.langfuse_stage_spans and settings.langfuse_env_file):
            return None
        return cls(
            enabled=True,
            env_file=settings.langfuse_env_file,
            query_command=settings.langfuse_query_command or DEFAULT_QUERY_COMMAND,
            query_timeout_sec=settings.langfuse_query_timeout_sec,
        )

    def publish(self, start_epoch: float, stage_sec: Mapping[str, Any]) -> None:
        if not self._enabled:
            return
        stages = dict(stage_sec)
        self._spawn(lambda: self._guarded(start_epoch, stages))

    def _guarded(self, start_epoch: float, stages: dict[str, Any]) -> None:
        try:
            self._publish_now(start_epoch, stages)
        except Exception as exc:  # noqa: BLE001
            log.warning("랭퓨즈 단계 span 기록에 실패했다 : %s", type(exc).__name__)

    def _publish_now(self, start_epoch: float, stages: dict[str, Any]) -> None:
        root = self._find_root(start_epoch)
        if root is None:
            log.info("랭퓨즈에서 이 턴의 루트 span 을 찾지 못해 단계 span 을 건너뛴다")
            return
        project_id, trace_id, root_span_id, root_end_micro = root
        spans = build_stage_spans(trace_id, root_span_id, start_epoch, stages)
        if spans:
            self._send(spans)
        end_micro = int(stage_end_epoch(start_epoch, stages) * 1_000_000)
        if end_micro > root_end_micro:
            for table in _EVENT_TABLES:
                self._query(_end_mutation(table, project_id, trace_id, root_span_id, end_micro))

    def _find_root(self, start_epoch: float) -> tuple[str, str, str, int] | None:
        start_ms = round(start_epoch * 1000)
        query = (
            "SELECT project_id, trace_id, span_id, ifNull(toUnixTimestamp64Micro(end_time), 0) "
            f"FROM events_core WHERE name = '{ROOT_SPAN_NAME}' AND is_deleted = 0 "
            f"AND start_time BETWEEN fromUnixTimestamp64Milli({start_ms - _START_MATCH_MS}) "
            f"AND fromUnixTimestamp64Milli({start_ms + _START_MATCH_MS}) "
            "ORDER BY event_ts DESC LIMIT 1 FORMAT TSV"
        )
        deadline = self._monotonic() + self._find_timeout_sec
        while True:
            row = _parse_root(self._query(query))
            if row is not None:
                return row
            if self._monotonic() + self._poll_sec > deadline:
                return None
            self._sleep(self._poll_sec)

    def _query(self, query: str) -> str:
        done = self._run(
            [*self._query_command, query],
            capture_output=True,
            text=True,
            timeout=self._query_timeout_sec,
            check=False,
        )
        if done.returncode != 0:
            raise RuntimeError(f"query exit {done.returncode}")
        return str(done.stdout or "")

    def _send(self, spans: list[dict[str, Any]]) -> None:
        env = _read_env_file(self._env_file)
        public, secret = env.get("LANGFUSE_PUBLIC_KEY", ""), env.get("LANGFUSE_SECRET_KEY", "")
        if not (public and secret):
            log.warning("랭퓨즈 키를 %s 에서 읽지 못해 단계 span 을 보내지 않는다", self._env_file)
            return
        token = base64.b64encode(f"{public}:{secret}".encode()).decode()
        body = {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "slack-cli-agent"}},
                        ]
                    },
                    "scopeSpans": [{"scope": {"name": "slack_cli_agent.stage_sec"}, "spans": spans}],
                }
            ]
        }
        base = env.get("LANGFUSE_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
        self._http_post(
            base + OTLP_PATH,
            {
                "Authorization": f"Basic {token}",
                "Content-Type": "application/json",
                "x-langfuse-ingestion-version": "4",
            },
            body,
        )


def _parse_root(stdout: str) -> tuple[str, str, str, int] | None:
    for line in stdout.splitlines():
        cells = line.split("\t")
        if len(cells) < 4:
            continue
        project_id, trace_id, span_id = cells[0], cells[1], cells[2]
        if not (_PROJECT_ID.fullmatch(project_id) and _TRACE_ID.fullmatch(trace_id) and _SPAN_ID.fullmatch(span_id)):
            continue
        try:
            return project_id, trace_id, span_id, int(cells[3])
        except ValueError:
            continue
    return None


def _end_mutation(table: str, project_id: str, trace_id: str, span_id: str, end_micro: int) -> str:
    return (
        f"ALTER TABLE {table} UPDATE end_time = fromUnixTimestamp64Micro({end_micro}) "
        f"WHERE project_id = '{project_id}' AND trace_id = '{trace_id}' AND span_id = '{span_id}' "
        "SETTINGS mutations_sync = 1"
    )


__all__ = ["ROOT_SPAN_NAME", "StageSpanPublisher", "build_stage_spans", "stage_end_epoch"]
