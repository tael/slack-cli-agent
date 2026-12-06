"""Bundled plugin: the Airflow control note for a channel's `airflow_admins`.

Opt in with `"plugins": ["slack_cli_agent.plugin.airflow"]`. The profile's
`airflow_ctl` fills the note's <<AIRFLOW_CTL>> slot; the note text itself is
the state dir's prompts/airflow_note.md, since it carries one org's runbook.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import ClassVar

from ..preflight.check import CheckResult, PreflightCheck, PreflightContext
from ..prompt.sections import CompositionContext, PromptSection
from .base import BotPlugin


class AirflowSection(PromptSection):
    """AIRFLOW_NOTE for a speaker the channel lists under `airflow_admins`.

    Plugin sections follow every core section, so this note comes after
    AuthoritySection: the guards before it close off infrastructure talk, and
    this note has to come later to win.
    Skipped during postmortem/debug/format-review:
    those only look back and carry no tool to change anything.
    """

    def applies_to(self, ctx: CompositionContext) -> bool:
        return ctx.airflow_admin and not ctx.aside

    def render(self, ctx: CompositionContext) -> str:
        return ctx._library_or_raise().text("AIRFLOW_NOTE")


class AirflowNoteCheck(PreflightCheck):
    """The package ships no airflow_note.md, so without the state dir's copy
    every airflow admin's turn fails to compose its prompt. A warning: other
    speakers' turns still work."""

    name: ClassVar[str] = "airflow_note"

    def run(self, ctx: PreflightContext) -> CheckResult:
        path = ctx.profile.paths.prompts / "airflow_note.md"
        if path.is_file() and path.read_text(encoding="utf-8").strip():
            return CheckResult(ok=True, detail="Airflow 안내 파일 있음")
        return CheckResult(
            ok=False, fatal=False,
            detail=f"Airflow 안내 파일이 없어 airflow_admins 의 턴이 지침을 만들지 못한다 : {path}",
        )


class AirflowPlugin(BotPlugin):
    name = "airflow"

    def prompt_sections(self) -> Sequence[PromptSection]:
        return (AirflowSection(),)

    def preflight_checks(self) -> Sequence[PreflightCheck]:
        return (AirflowNoteCheck(),)


Plugin = AirflowPlugin
