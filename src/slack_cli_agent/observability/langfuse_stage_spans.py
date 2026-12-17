"""Bot stages (audit stage_sec) as spans on the turn's Langfuse trace.

The Langfuse hook runs inside the engine process, so its turn span ends at the
last transcript row and knows nothing of the handler's own stages or of the
post. The bot therefore names the trace itself: it derives a trace id from the
request, hands it to the engine as SCA_LANGFUSE_TRACE_ID (the hook adopts it as
its turn span's trace id), and after the post sends its own "Slack Turn" span
covering request receipt to post, with one child span per stage, over the
OTLP endpoint. The hook's turn span is never touched and nothing is looked up
in the trace store.

Everything runs off the request thread and fails open: a Langfuse that is down,
slow or missing costs the turn nothing.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..config.settings import RuntimeSettings

log = logging.getLogger(__name__)

TURN_SPAN_NAME = "Slack Turn"
STAGE_SPAN_PREFIX = "bot."
TOTAL_KEY = "total_sec"
DEFAULT_BASE_URL = "http://localhost:3100"
OTLP_PATH = "/api/public/otel/v1/traces"
TRACE_ID_ENV = "SCA_LANGFUSE_TRACE_ID"

_HTTP_TIMEOUT_SEC = 10

HttpPost = Callable[[str, Mapping[str, str], dict[str, Any]], None]


def turn_trace_id(channel: str, ts: str, start_epoch: float) -> str:
    """The 32-hex trace id of one request, the same on the engine and bot side."""
    return hashlib.sha256(f"slack-turn:{channel}:{ts}:{start_epoch:.3f}".encode()).hexdigest()[:32]


def _span_id(trace_id: str, label: str) -> str:
    return hashlib.sha256(f"{trace_id}:{label}".encode()).hexdigest()[:16]


def _attributes(source: str) -> list[dict[str, Any]]:
    return [
        {"key": "langfuse.observation.type", "value": {"stringValue": "span"}},
        {"key": "langfuse.observation.metadata.source", "value": {"stringValue": source}},
    ]


def _stage_seconds(stage_sec: Mapping[str, Any]) -> list[tuple[str, float]]:
    rows: list[tuple[str, float]] = []
    for name, raw in stage_sec.items():
        if name == TOTAL_KEY:
            continue
        try:
            rows.append((name, max(0.0, float(raw))))
        except (TypeError, ValueError):
            continue
    return rows


def build_turn_span(trace_id: str, start_epoch: float, stage_sec: Mapping[str, Any]) -> dict[str, Any]:
    """The span that covers the whole turn, request receipt to post.

    Stages and the total are rounded separately upstream, so the stages can sum
    to more than the total; the turn span never ends before its last child.
    """
    last_child_end = start_epoch
    for _, seconds in _stage_seconds(stage_sec):
        last_child_end += seconds
    end_epoch = max(start_epoch + float(stage_sec.get(TOTAL_KEY) or 0.0), last_child_end)
    return {
        "traceId": trace_id,
        "spanId": _span_id(trace_id, "turn"),
        "name": TURN_SPAN_NAME,
        "kind": 1,
        "startTimeUnixNano": str(int(start_epoch * 1e9)),
        "endTimeUnixNano": str(int(end_epoch * 1e9)),
        "attributes": _attributes("slack_turn"),
    }


def build_stage_spans(
    trace_id: str,
    start_epoch: float,
    stage_sec: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """One OTLP span per stage, laid end to end under the turn span.

    Span ids derive from the trace and stage name so a resend replaces the
    stored span instead of adding a second one.
    """
    spans: list[dict[str, Any]] = []
    cursor = start_epoch
    for name, seconds in _stage_seconds(stage_sec):
        begin, cursor = cursor, cursor + seconds
        spans.append(
            {
                "traceId": trace_id,
                "spanId": _span_id(trace_id, f"stage:{name}"),
                "parentSpanId": _span_id(trace_id, "turn"),
                "name": f"{STAGE_SPAN_PREFIX}{name}",
                "kind": 1,
                "startTimeUnixNano": str(int(begin * 1e9)),
                "endTimeUnixNano": str(int(cursor * 1e9)),
                "attributes": _attributes("stage_sec"),
            }
        )
    return spans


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


MAX_INFLIGHT_SENDS = 4


class BoundedSpawner:
    """Runs jobs on daemon threads, at most `limit` at once; the rest are dropped.

    A stalled OTLP endpoint holds each sender for the HTTP timeout, so an
    unbounded spawn grows threads and sockets with every posted turn.
    """

    def __init__(self, limit: int = MAX_INFLIGHT_SENDS) -> None:
        self._slots = threading.BoundedSemaphore(limit)
        self._lock = threading.Lock()
        self.dropped = 0

    def _count_drop(self) -> None:
        with self._lock:
            self.dropped += 1
            dropped = self.dropped
        if dropped & (dropped - 1) == 0:
            log.warning("랭퓨즈 전송이 밀려 단계 span %d건을 버렸다", dropped)

    def __call__(self, fn: Callable[[], None]) -> None:
        if not self._slots.acquire(blocking=False):
            self._count_drop()
            return

        def run() -> None:
            try:
                fn()
            finally:
                self._slots.release()

        try:
            threading.Thread(target=run, name="langfuse-stage-spans", daemon=True).start()
        except BaseException:
            self._slots.release()
            self._count_drop()
            raise


class StageSpanPublisher:
    def __init__(
        self,
        *,
        enabled: bool,
        env_file: str,
        http_post: HttpPost = _http_post,
        spawn: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        self._enabled = enabled
        self._env_file = env_file
        self._http_post = http_post
        self._spawn = spawn if spawn is not None else BoundedSpawner()

    @property
    def dropped(self) -> int:
        return getattr(self._spawn, "dropped", 0)

    @classmethod
    def from_settings(cls, settings: RuntimeSettings) -> StageSpanPublisher | None:
        if not (settings.langfuse_stage_spans and settings.langfuse_env_file):
            return None
        return cls(enabled=True, env_file=settings.langfuse_env_file)

    def publish(self, channel: str, ts: str, start_epoch: float, stage_sec: Mapping[str, Any]) -> None:
        if not self._enabled:
            return
        trace_id = turn_trace_id(channel, ts, start_epoch)
        stages = dict(stage_sec)
        try:
            self._spawn(lambda: self._guarded(trace_id, start_epoch, stages))
        except Exception as exc:  # noqa: BLE001
            log.warning("랭퓨즈 단계 span 기록을 시작하지 못했다 : %s", type(exc).__name__)

    def _guarded(self, trace_id: str, start_epoch: float, stages: dict[str, Any]) -> None:
        try:
            spans = [build_turn_span(trace_id, start_epoch, stages)]
            spans.extend(build_stage_spans(trace_id, start_epoch, stages))
            self._send(spans)
        except Exception as exc:  # noqa: BLE001
            log.warning("랭퓨즈 단계 span 기록에 실패했다 : %s", type(exc).__name__)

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


__all__ = [
    "TRACE_ID_ENV",
    "TURN_SPAN_NAME",
    "BoundedSpawner",
    "StageSpanPublisher",
    "build_stage_spans",
    "build_turn_span",
    "turn_trace_id",
]
