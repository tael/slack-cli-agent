"""Dependency bundles for ``RequestPipeline``.

Each bundle groups constructor arguments that are read together. Field names
equal the argument names they replace, so no two bundles share a field name.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .ack_claims import AckClaims


@dataclass(frozen=True, kw_only=True)
class PlanOptions:
    # > 0 turns on the engine planner (guard/plan_start) and its one-time
    # injection (guard/pretool/plan_gate). Set as PLAN_GATE on turns
    # FlowSection applies to; 0 leaves it off.
    plan_gate_responses: int = 0
    # {workflow id: description} the planner classifies each request into
    # (guard/plan_start, record only). Empty leaves classification off.
    plan_workflows: Mapping[str, str] | None = None
    # True asks the planner for intake fields too (SCA_PLAN_INTAKE, record only).
    plan_intake: bool = False
    # "combined" has the planner refine the request first (SCA_PLAN_REFINE).
    plan_refine: str = ""
    plan_intake_inject: bool = False
    plan_intake_check: bool = False
    # True asks the planner for ordered steps and writes the step ledger (SCA_PLAN_STEPS).
    plan_steps: bool = False
    # Where the bot's skills live; scanned per turn for SCA_PLAN_SKILLS.
    plan_skills_dir: Path | None = None
    plan_intake_schema: int = 1
    plan_output_check: str = ""
    # (engine name, session id) -> the planner's plan file content or None.
    # Lets the request row carry the classification; None leaves the row
    # without plan_* fields.
    plan_result: Callable[[str, str, Path | None], Mapping[str, Any] | None] | None = None
    # (engine, session id, cwd the engine ran in) -> plan file path.
    plan_file: Callable[[str, str, Path], Path | None] | None = None
    plan_prestart: bool = False


@dataclass(frozen=True, kw_only=True)
class AckOptions:
    # Posts the planner's ack once when the answer is still unfinished
    # intake_ack_after_sec after the request started.
    intake_ack: bool = False
    intake_ack_after_sec: float = 12.0
    # The claude main model's `ACK:` line becomes the ack (RuntimeSettings.main_ack).
    main_ack: bool = False
    # First-ack claim files shared with the ingress process; None leaves this pipeline the only poster.
    ack_claims: AckClaims | None = None
