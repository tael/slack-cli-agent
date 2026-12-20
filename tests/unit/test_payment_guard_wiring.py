"""settings.payment_guard reaches the hooks as SCA_PAYMENT_GUARD."""

from __future__ import annotations

import json

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.guard import payment_config
from slack_cli_agent.guard.payment_config import PaymentGuardConfig

_BLOCK = {
    "protected_paths": ["acme-owner"],
    "protected_keychain_services": ["acmepay-pin"],
    "gated_commands": ["pay-pin"],
    "env_override_names": ["HOME"],
    "command_state_markers": ["pay-pin/"],
}


def test_env_name_is_in_the_engine_environment_allowlist() -> None:
    assert payment_config.ENV in ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS


def test_setting_defaults_to_nothing_protected_by_name() -> None:
    settings = RuntimeSettings()
    config = PaymentGuardConfig.from_mapping(settings.payment_guard)
    assert config == PaymentGuardConfig()
    assert config.to_env_value() == ""


def test_profile_block_survives_the_settings_override_and_the_env_round_trip() -> None:
    settings = RuntimeSettings().override({"payment_guard": _BLOCK, "no_such_key": 1})
    value = PaymentGuardConfig.from_mapping(settings.payment_guard).to_env_value()
    assert json.loads(value)["gated_commands"] == ["pay-pin"]
    assert PaymentGuardConfig.from_env({payment_config.ENV: value}) == PaymentGuardConfig.from_mapping(_BLOCK)


def test_unknown_and_mistyped_entries_are_dropped() -> None:
    config = PaymentGuardConfig.from_mapping({"gated_commands": ["a", 3, "", " b "], "extra": ["x"]})
    assert config.gated_commands == ("a", "b")
