"""Where the environment moves the finish review away from its built-in defaults, and which way.

The overrides stay in effect; this only makes a loosening one visible.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from slack_cli_agent.guard import finish_modes, finish_review

#: Tiers whose turn the bot itself caps the model verify at one block.
VERIFY_ONE_BLOCK_TIERS: frozenset[str] = frozenset({"owner_trusted", "owner"})


@dataclass(frozen=True)
class EnvDifference:
    name: str
    default: str
    effective: str
    loosens: bool

    def __str__(self) -> str:
        return f"{self.name}: {self.default} -> {self.effective}"


def _mode_differences(env: Mapping[str, str]) -> list[EnvDifference]:
    found = []
    defaults = finish_modes.resolve_rule_modes({})
    if finish_modes.quality_blocks(env):
        found.append(EnvDifference("quality_mode", "observe", "block", False))
    for name, mode in finish_modes.resolve_rule_modes(env).items():
        spec = finish_review.RULE_SPECS.get(name)
        if spec is None:
            continue
        default = defaults.get(name, spec.mode)
        if mode != default:
            found.append(EnvDifference(f"mode:{name}", default, mode, mode != "block"))
    return found


def _default_cap(name: str, env: Mapping[str, str]) -> int | None:
    if name == "verify" and (env.get("TURN_TIER") or "").strip() in VERIFY_ONE_BLOCK_TIERS:
        return finish_review.VERIFY_MAX_BLOCKS
    return finish_review.RULE_SPECS[name].max_blocks


def _cap_differences(env: Mapping[str, str]) -> list[EnvDifference]:
    found = []
    for name, cap in finish_review.resolve_rule_caps(env).items():
        default = _default_cap(name, env)
        if cap != default:
            loosens = default is None or cap < default
            found.append(EnvDifference(f"cap:{name}", "none" if default is None else str(default), str(cap), loosens))
    return found


def env_differences(env: Mapping[str, str]) -> list[EnvDifference]:
    """Every value the finish review reads from `env` that is not its default."""
    found = _mode_differences(env)
    budget = finish_review.resolve_rewrite_budget(env)
    default_budget = finish_review.REWRITE_BUDGET
    if budget != default_budget:
        found.append(EnvDifference("rewrite_budget", str(default_budget), str(budget), budget < default_budget))
    found += _cap_differences(env)
    if not finish_review.resolve_verify_settings(env)[0]:
        found.append(EnvDifference("verify", "on", "off", True))
    output_mode = finish_review.plan_output_mode(env)
    if output_mode:
        found.append(EnvDifference("output_check", "off", output_mode, False))
    return found


def loosened(env: Mapping[str, str]) -> list[str]:
    return [str(d) for d in env_differences(env) if d.loosens]


def alert_loosened(env: Mapping[str, str], notify: Callable[[str], object]) -> None:
    """Tells the owner which overrides in `env` make the finish review block less."""
    found = loosened(env)
    if found:
        notify("종료 검수가 환경변수로 기본값보다 완화된 상태로 기동함 (설정은 그대로 적용됨)\n" + "\n".join(
            f"- {item}" for item in found))
