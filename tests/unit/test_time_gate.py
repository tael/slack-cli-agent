from __future__ import annotations

import pytest
import time_gate


def test_a_fast_unmarked_test_passes() -> None:
    assert time_gate.over_budget(0.4, set(), 1.0) is None


def test_a_slow_unmarked_test_fails_with_the_budget_in_the_message() -> None:
    message = time_gate.over_budget(1.5, set(), 1.0)
    assert message is not None
    assert "1.50s" in message and "1.00s" in message


@pytest.mark.parametrize("marker", ["slow", "integration", "real_cli"])
def test_marked_tests_are_exempt(marker: str) -> None:
    assert time_gate.over_budget(30.0, {marker}, 1.0) is None


def test_the_load_factor_widens_the_budget() -> None:
    assert time_gate.over_budget(2.5, set(), 3.0) is None
    assert time_gate.over_budget(3.5, set(), 3.0) is not None


def test_the_multiplier_takes_the_larger_of_env_floor_and_load_per_cpu() -> None:
    assert time_gate.multiplier({}, 0.5, 8) == 1.0
    assert time_gate.multiplier({time_gate.FACTOR_ENV: "3"}, 8.0, 8) == 3.0
    assert time_gate.multiplier({time_gate.FACTOR_ENV: "2"}, 40.0, 10) == 4.0


def test_an_unreadable_env_floor_falls_back_to_one() -> None:
    assert time_gate.multiplier({time_gate.FACTOR_ENV: "fast"}, 0.0, 4) == 1.0
