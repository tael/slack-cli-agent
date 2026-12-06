"""Bundled plugin: the Airflow control note for a channel's `airflow_admins`.

Opt in with `"plugins": ["slack_cli_agent.plugin.airflow"]`. The profile's
`airflow_ctl` fills the note's <<AIRFLOW_CTL>> slot; the note text itself is
the state dir's prompts/airflow_note.md, since it carries one org's runbook.
"""

from __future__ import annotations

from collections.abc import Sequence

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


class AirflowPlugin(BotPlugin):
    name = "airflow"

    def prompt_sections(self) -> Sequence[PromptSection]:
        return (AirflowSection(),)


Plugin = AirflowPlugin
