"""Starts a turn's planner beside the engine and hands the result to the hooks.

The plan is made by a one-shot haiku call the bot launches (core/oneshot_claude)
and written, unsettled, to a per-turn file whose path travels in
SCA_PLAN_PRESTART. The hooks (guard/plan_prestart) settle and deliver it.
Leaving the context kills a call still running and removes the files.
"""

from __future__ import annotations

import contextlib
import json
import logging
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol

from ..guard import lite_change, plan_agent
from ..guard import plan_prestart as hook
from ..guard import plan_start as ps
from ..guard.claude_call import result_event
from ..guard.delegation import delegation_from_env
from ..storage.atomic_file import write_text_atomic
from .oneshot_claude import OneShotResult

log = logging.getLogger(__name__)

#: Past this the plan no longer beats a serial planner call by much.
TIMEOUT_SEC = 40.0
JOIN_SEC = 2.0


class OneShotRunner(Protocol):
    def run(self) -> OneShotResult: ...

    def kill(self) -> None: ...


def parse_outcome(result: OneShotResult) -> tuple[str, dict[str, Any] | None]:
    """(status, raw plan) of the planner call: ok, timeout, error:<kind> or bad_output."""
    if result.timed_out:
        return "timeout", None
    if result.error:
        return "error:" + result.error, None
    event = result_event(result.stdout)
    if event is None:
        return "bad_output", None
    if event.get("is_error") or result.returncode not in (0, None):
        return "error:cli", None
    plan = ps.valid_plan(event.get("structured_output"))
    return ("ok", plan) if plan is not None else ("bad_output", None)


def planner_call(
    turn_env: Mapping[str, str], request: str, context: str,
) -> tuple[str, dict[str, Any]]:
    """The planner prompt and JSON schema for a turn's engine env, the way the hook reads them from its own."""
    env = dict(turn_env)
    delegation = delegation_from_env(env)
    workflows = ps.workflow_candidates(env)
    intake = ps.intake_enabled(env)
    refine = ps.refine_mode(env)
    version = ps.intake_schema(env)
    sources = ps.sources_list(env)
    steps = ps.steps_enabled(env)
    section = ps.steps_section(ps.skills_from_env(env), sources) if steps else ""
    text = plan_agent.with_guidance_rule(
        ps.planner_prompt(delegation, workflows, intake, sources, refine, version, section),
    )
    text = lite_change.with_section(text, env)
    workers = ps.registered_workers(env)
    text = text.replace(ps.delegate_line(ps.registered_workers()), ps.delegate_line(workers)) if delegation else text
    prompt = request
    if (workflows or intake or refine == "combined") and context:
        prompt = f"{request}\n\n{plan_agent.CONTEXT_HEAD}\n{context}\n"
    if block := plan_agent.guidance_block(env):
        prompt = f"{prompt.rstrip(chr(10))}\n\n{block}"
    schema = ps.schema(delegation, workflows, intake, refine, version, steps)
    if delegation:
        schema["properties"]["branches"]["items"]["properties"]["delegate"]["enum"] = ["none", *workers]
    return text + prompt, lite_change.with_schema(schema, env)


def new_result_path(directory: Path | None = None) -> Path:
    return (directory or Path(tempfile.gettempdir())) / f"sca-plan-prestart-{uuid.uuid4().hex}.json"


class PlanPrestart:
    """Context manager around one planner call. `path` is what the hooks read."""

    def __init__(
        self, runner: OneShotRunner, *, turn_id: str, model: str, timeout_sec: float = TIMEOUT_SEC,
        directory: Path | None = None, now: Callable[[], float] = time.time, path: Path | None = None,
    ) -> None:
        self._runner = runner
        self._turn_id = turn_id
        self._model = model
        self._timeout = timeout_sec
        self._now = now
        self.path = path or new_result_path(directory)
        self._started = 0.0
        self._lock = threading.Lock()
        self._closed = False
        self._thread: threading.Thread | None = None

    def __enter__(self) -> PlanPrestart:
        self._started = self._now()
        self._write({"status": hook.RUNNING})
        self._thread = threading.Thread(target=self._work, name="plan-prestart", daemon=True)
        self._thread.start()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None,
    ) -> None:
        with self._lock:
            self._closed = True
        self._runner.kill()
        if self._thread is not None:
            self._thread.join(JOIN_SEC)
        for path in (self.path, hook._claim_path(self.path), hook.passed_path(self.path)):
            with contextlib.suppress(OSError):
                path.unlink()

    def _record(self, fields: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "turn_id": self._turn_id, "model": self._model, "started_at": self._started,
            "timeout_sec": self._timeout, **fields,
        }

    def _write(self, fields: Mapping[str, Any]) -> None:
        with self._lock:
            if not self._closed:
                write_text_atomic(self.path, json.dumps(self._record(fields), ensure_ascii=False))

    def _work(self) -> None:
        try:
            result = self._runner.run()
            status, plan = parse_outcome(result)
            elapsed = round(result.elapsed_sec, 1)
        except Exception as exc:
            log.warning("계획 미리 시작 실패", exc_info=True)
            status, plan, elapsed = "error:" + type(exc).__name__, None, 0.0
        with contextlib.suppress(OSError):
            self._write({"status": status, "plan": plan, "elapsed_sec": elapsed, "finished_at": self._now()})
