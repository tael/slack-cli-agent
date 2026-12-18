from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def _pytest_options() -> dict[str, Any]:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]


def test_warnings_are_errors() -> None:
    assert _pytest_options().get("filterwarnings", [])[:1] == ["error"]


def test_unregistered_markers_and_unknown_config_keys_fail() -> None:
    addopts = _pytest_options()["addopts"].split()
    assert "--strict-markers" in addopts
    assert "--strict-config" in addopts


def test_every_warning_ignore_names_its_category_and_message() -> None:
    for entry in _pytest_options().get("filterwarnings", [])[1:]:
        action, message, category = [*entry.split(":"), "", ""][:3]
        assert action.strip() == "ignore"
        assert message.strip() and category.strip(), f"{entry}: an ignore must be narrowed to one message and category"
