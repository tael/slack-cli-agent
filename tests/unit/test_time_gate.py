from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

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


def test_a_call_that_only_waited_for_a_cpu_passes_but_a_busy_one_fails() -> None:
    assert time_gate.over_budget(13.8, set(), 5.0, cpu_sec=0.3) is None
    assert time_gate.over_budget(13.8, set(), 5.0, cpu_sec=4.0) is not None
    assert time_gate.over_budget(13.8, set(), 5.0, cpu_sec=None) is not None


def test_the_load_factor_widens_the_budget() -> None:
    assert time_gate.over_budget(2.5, set(), 3.0) is None
    assert time_gate.over_budget(3.5, set(), 3.0) is not None


def test_the_multiplier_takes_the_larger_of_env_floor_and_load_per_cpu() -> None:
    assert time_gate.multiplier({}, 0.5, 8) == 1.0
    assert time_gate.multiplier({time_gate.FACTOR_ENV: "3"}, 8.0, 8) == 3.0
    assert time_gate.multiplier({time_gate.FACTOR_ENV: "2"}, 40.0, 10) == 4.0


def test_an_unreadable_env_floor_falls_back_to_one() -> None:
    assert time_gate.multiplier({time_gate.FACTOR_ENV: "fast"}, 0.0, 4) == 1.0


@pytest.fixture
def conftest_hook(request: pytest.FixtureRequest) -> Any:
    """The makereport hook the repo conftest registered with pytest, found through the plugin manager."""
    impls = request.config.pluginmanager.hook.pytest_runtest_makereport.get_hookimpls()
    (found,) = [i for i in impls if str(getattr(i.plugin, "__file__", "")).endswith("tests/conftest.py")]
    return found.function


class _Item:
    def __init__(self, *marks: str) -> None:
        self.stash: Any = {}
        self._marks = [SimpleNamespace(name=name) for name in marks]

    def iter_markers(self) -> list[Any]:
        return self._marks


def _run_hook(
    conftest_hook: Any, item: _Item, *, when: str = "call", passed: bool = True, duration: float = 1e6
) -> Any:
    report = SimpleNamespace(when=when, passed=passed, duration=duration, outcome="passed", longrepr=None)
    hook = conftest_hook(item, None)
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(SimpleNamespace(get_result=lambda: report))
    return report


def test_the_conftest_registers_the_hook_and_it_fails_an_unmarked_call_over_budget(conftest_hook: Any) -> None:
    report = _run_hook(conftest_hook, _Item())
    assert report.outcome == "failed" and "budget" in report.longrepr


@pytest.mark.parametrize("marker", ["slow", "integration", "real_cli"])
def test_the_conftest_hook_spares_a_marked_test(conftest_hook: Any, marker: str) -> None:
    assert _run_hook(conftest_hook, _Item(marker)).outcome == "passed"


def test_the_conftest_hook_ignores_setup_and_an_already_failed_call(conftest_hook: Any) -> None:
    assert _run_hook(conftest_hook, _Item(), when="setup").outcome == "passed"
    assert _run_hook(conftest_hook, _Item(), passed=False).longrepr is None


def test_a_call_within_budget_stays_passed(conftest_hook: Any) -> None:
    assert _run_hook(conftest_hook, _Item(), duration=0.01).outcome == "passed"


def test_the_conftest_hook_passes_a_stalled_call_with_little_cpu(conftest_hook: Any) -> None:
    item = _Item()
    item.stash = {conftest_hook.__globals__["_CALL_CPU"]: 0.1}
    assert _run_hook(conftest_hook, item).outcome == "passed"


def test_the_env_factor_is_the_value_captured_at_import(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time_gate, "ENV_FACTOR", "5")
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    assert "SCA_TEST_TIME_FACTOR" not in os.environ
    assert time_gate.current_multiplier() == 5.0
