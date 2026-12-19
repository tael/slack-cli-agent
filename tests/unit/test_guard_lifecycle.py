from __future__ import annotations

from slack_cli_agent.guard import lifecycle
from slack_cli_agent.guard.lifecycle import GuardStats, evaluate
from slack_cli_agent.guard.pretool import dispatch

EFFICIENCY = lifecycle.BY_NAME["serial_read_guard"]
SAFETY = lifecycle.BY_NAME["payment_secret_guard"]


def test_every_registered_guard_has_metadata() -> None:
    registered = {name for name, _module, _bash in dispatch.ORDER}
    assert registered == set(lifecycle.BY_NAME)
    assert len(lifecycle.LIFECYCLE) == len(lifecycle.BY_NAME)


def test_shadow_promotes_after_three_days() -> None:
    assert evaluate(EFFICIENCY, GuardStats("shadow", days_in_state=2)) == "shadow"
    assert evaluate(EFFICIENCY, GuardStats("shadow", days_in_state=3)) == "deny"


def test_low_precision_demotes_to_shadow() -> None:
    stats = GuardStats("deny", days_in_state=10, precision=0.19)
    assert evaluate(EFFICIENCY, stats) == "shadow"
    assert evaluate(EFFICIENCY, GuardStats("deny", days_in_state=10, precision=0.2)) == "deny"


def test_sixty_idle_days_retires() -> None:
    assert evaluate(EFFICIENCY, GuardStats("deny", 70, days_since_last_deny=59)) == "deny"
    assert evaluate(EFFICIENCY, GuardStats("deny", 70, days_since_last_deny=60)) == "retired"
    assert evaluate(EFFICIENCY, GuardStats("deny", 70, days_since_since=60)) == "retired"


def test_safety_guard_is_never_demoted_or_retired() -> None:
    stats = GuardStats("deny", 90, precision=0.0, days_since_last_deny=90)
    assert evaluate(SAFETY, stats) == "deny"
