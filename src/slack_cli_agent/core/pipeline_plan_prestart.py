"""Plan stage of RequestPipeline: the planner prestart and the plan fields of the request row."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..guard.plan_agent import EFFORT_ENV, PRESTART_ENV, recorded_status
from ..guard.plan_short import short_call
from ..guard.plan_start import (
    DEFAULT_MODEL,
    PLAN_MODEL_ENV,
    PROMPT_TAIL_CHARS,
    intake_enabled,
    recent_context,
    refine_mode,
    strip_request_header,
    workflow_candidates,
)
from ..guard.pretool.plan_gate import AGENT_DELEGATION_ENV, PLAN_GATE_ENV, intake_view
from ..reliability.restart import TURN_ID_ENV
from .errors import ConfigError
from .oneshot_claude import OneShotClaude, claude_executable
from .pipeline_ack import _transcript_of_plan
from .plan_prestart import TIMEOUT_SEC, PlanPrestart, planner_call

if TYPE_CHECKING:
    from ..engine.base import Engine
    from .pipeline import _Turn

log = logging.getLogger(__name__)

PRESTART_ENGINE = "claude"


class PlanStageMixin:
    _engine: Engine
    _plan_prestart: bool
    _plan_file: Callable[[str, str, Path | None], Path | None] | None
    _plan_workflows: Mapping[str, str]
    _plan_intake: bool
    _plan_result: Callable[[str, str, Path | None], Mapping[str, Any] | None] | None

    def _plan_prestart_applies(self, engine_env: Mapping[str, str]) -> bool:
        """The option is on, the turn is a delegating one on the plan flow and its main is claude."""
        return bool(
            self._plan_prestart and PLAN_GATE_ENV in engine_env and AGENT_DELEGATION_ENV in engine_env
            and self._engine.serving_name() == PRESTART_ENGINE and not short_call(engine_env)
        )

    def _plan_prestart_stage(self, turn: _Turn) -> AbstractContextManager[Any]:
        """The context that runs the planner beside the engine; adds the result path to the turn's engine env."""
        env = turn.request.engine_env
        if not self._plan_prestart_applies(env):
            return nullcontext()
        request = strip_request_header(turn.request.prompt)[-PROMPT_TAIL_CHARS:]
        prompt, schema = planner_call(env, request, self._plan_prestart_context(turn, request))
        engine_env = {**os.environ, **env}
        claude_env = self._engine.environment_policy().build(engine_env)
        binary = self._engine_binary()
        model = env.get(PLAN_MODEL_ENV) or DEFAULT_MODEL
        runner = self._oneshot_claude(
            prompt, model=model, env=claude_env, json_schema=schema, executable=claude_executable(binary, claude_env),
            cwd=turn.workdir, effort=env.get(EFFORT_ENV, ""),
        )
        early = env.get(PRESTART_ENV)
        prestart = PlanPrestart(
            runner, turn_id=env.get(TURN_ID_ENV, ""), model=model, path=Path(early) if early else None,
        )
        turn.request = replace(turn.request, engine_env={**env, PRESTART_ENV: str(prestart.path)})
        return prestart

    def _prestart_or_serial(self, turn: _Turn) -> AbstractContextManager[Any]:
        """The prestart stage, or a no-op when building it fails: the turn then runs the serial path.

        Only the construction is guarded; the engine call inside the `with` keeps its own errors.
        """
        try:
            return self._plan_prestart_stage(turn)
        except Exception as exc:  # an optional stage must not end the request
            log.warning("계획 선기동 단계 구성 실패", exc_info=True)
            turn.plan_prestart_audit = {
                "plan_prestart_status": "error", "plan_prestart_error": type(exc).__name__[:80],
            }
            return nullcontext()

    def _plan_audit_fields(self, turn: _Turn, session_id: str | None, *, start: float) -> dict[str, Any]:
        """Plan fields of the request row, with a stage build failure taking precedence."""
        if turn.fast_path:
            return dict(turn.fast_path)
        return {
            **self._plan_workflow_fields(session_id, workdir=turn.workdir, start=start),
            **turn.plan_prestart_audit,
        }

    def _engine_binary(self) -> Path | None:
        try:
            return getattr(getattr(self._engine, "spec", None), "binary", None)
        except ConfigError:
            return None

    def _plan_prestart_context(self, turn: _Turn, request: str) -> str:
        """The conversation before this request, read from the session transcript the way the hook does."""
        env = dict(turn.request.engine_env)
        if not (workflow_candidates(env) or intake_enabled(env) or refine_mode(env)):
            return ""
        session = turn.request.session_id
        if self._plan_file is None or not session:
            return ""
        transcript = _transcript_of_plan(self._plan_file(self._engine.serving_name(), session, turn.workdir))
        return recent_context(str(transcript), request) if transcript is not None else ""

    @staticmethod
    def _oneshot_claude(prompt: str, *, effort: str = "", **kwargs: Any) -> OneShotClaude:
        runner = OneShotClaude(prompt, timeout_sec=TIMEOUT_SEC, **kwargs)
        runner.use_effort(effort)
        return runner

    def _plan_workflow_fields(
        self, session_id: str | None, *, workdir: Path | None, start: float,
    ) -> dict[str, Any]:
        """Fields recording the plan call's workflow classification on the request row. Record-only.

        Planning is async, so the plan may be missing or unfinished when the row is written.
        The reason a classification could not be read goes to `plan_status`.

        - ok: classified; plan_workflow_id, plan_workflow_confidence, plan_workflow_reason
        - ok_no_workflow: plan succeeded but the value was outside the candidates and dropped
        - pending/skipped/timeout/error:*/bad_output: the plan file's status as is; short: see recorded_status
        - no_plan_file: no plan file (hook did not run for this request or session path not found)
        - stale: plan file predates this request
        - read_error: read raised
        """
        if not (self._plan_workflows or self._plan_intake) or self._plan_result is None:
            return {}
        try:
            plan = (
                self._plan_result(self._engine.serving_name(), session_id, workdir)
                if session_id else None
            )
        except Exception as exc:  # recording must not block the request
            log.warning("계획 파일 읽기 실패", exc_info=True)
            return {"plan_status": "read_error", "plan_error": f"{type(exc).__name__}"[:80]}
        if not plan:
            return {"plan_status": "no_plan_file"}
        stamp = plan.get("finished_at") or plan.get("started_at")
        if isinstance(stamp, (int, float)) and stamp < start - 1.0:
            return {"plan_status": "stale"}
        status = recorded_status(plan)
        fields: dict[str, Any] = {"plan_status": status, **self._plan_prestart_fields(plan)}
        if status != "ok":
            return fields
        if isinstance(plan.get("finished_at"), (int, float)):
            fields["plan_ready_sec"] = round(plan["finished_at"] - start, 1)
        if self._plan_intake:
            fields.update(self._plan_intake_fields(plan))
        if not self._plan_workflows:
            return fields
        if plan.get("workflow") and plan.get("workflow_confidence"):
            fields["plan_workflow_id"] = plan["workflow"]
            fields["plan_workflow_confidence"] = plan["workflow_confidence"]
            if plan.get("workflow_reason"):
                fields["plan_workflow_reason"] = str(plan["workflow_reason"])[:200]
        else:
            fields["plan_status"] = "ok_no_workflow"
        return fields

    @staticmethod
    def _plan_prestart_fields(plan: Mapping[str, Any]) -> dict[str, Any]:
        """How the plan reached the main: absent without the option, "serial" when the prestart was not used."""
        checked = plan.get("late_change_check")
        fields: dict[str, Any] = {"plan_late_change_check": checked} if isinstance(checked, str) else {}
        status = plan.get("prestart_status")
        if not isinstance(status, str) or not status:
            return fields
        fields.update(plan_prestart_status=status, plan_delivery=str(plan.get("delivery") or "serial"))
        for key, name in (("prestart_elapsed_sec", "plan_prestart_sec"), ("wait_sec", "plan_wait_sec")):
            if isinstance(plan.get(key), (int, float)):
                fields[name] = plan[key]
        return fields

    @staticmethod
    def _plan_intake_fields(plan: Mapping[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        for key, limit in (("intent", 200), ("ack", 300), ("ask", 200)):
            value = plan.get(key)
            if isinstance(value, str) and value:
                fields[f"plan_{key}"] = value[:limit]
        view = intake_view(dict(plan))
        for key, items in (("assumed", view.assumed), ("missing", view.missing)):
            if items:
                fields[f"plan_{key}"] = [str(item)[:100] for item in items[:5]]
        checks = view.checks
        if checks is not None:
            fields["plan_checks_count"] = len(checks)
            fields["plan_checks"] = [
                {"what": str(item.get("what", ""))[:100], "how": str(item.get("how", ""))[:100]}
                for item in checks[:5] if isinstance(item, dict)
            ]
        return fields
