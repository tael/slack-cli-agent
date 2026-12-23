"""Which finish-review rules block and which only record, from the environment."""

from __future__ import annotations

from collections.abc import Mapping

from slack_cli_agent.guard import review_rules as rules

RULE_MODES_ENV = "SCA_FINISH_RULE_MODES"
#: "block" makes the quality rules block again; anything else only records them.
QUALITY_MODE_ENV = "SCA_FINISH_QUALITY_MODE"

_TABLE_MODES: dict[str, str] = {spec.name: spec.mode for spec in rules.RULES}


def quality_blocks(env: Mapping[str, str]) -> bool:
    return (env.get(QUALITY_MODE_ENV) or "").strip().lower() == rules.MODE_BLOCK


def resolve_rule_modes(env: Mapping[str, str]) -> dict[str, str]:
    """Rule modes that differ from the table. Outside review_rules.ENFORCED_RULES
    every rule is "log" unless SCA_FINISH_QUALITY_MODE is "block", and a pair in
    SCA_FINISH_RULE_MODES wins over both; malformed pairs are ignored."""
    modes: dict[str, str] = {}
    if not quality_blocks(env):
        modes = {spec.name: rules.MODE_LOG for spec in rules.RULES if spec.name not in rules.ENFORCED_RULES}
    for pair in (env.get(RULE_MODES_ENV) or "").split(","):
        name, sep, mode = pair.partition("=")
        if sep and name.strip() and mode.strip() in rules.MODES:
            modes[name.strip()] = mode.strip()
    return modes


def rule_observed(name: str, modes: Mapping[str, str]) -> bool:
    """Whether a finding of table rule `name` is only recorded under `modes`."""
    return modes.get(name, _TABLE_MODES[name]) == rules.MODE_LOG
