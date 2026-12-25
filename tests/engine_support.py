from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.engine.base import EngineRequest
from slack_cli_agent.engine.tool_selection import ToolSelection

_workdirs: list[Path] = []


@pytest.fixture
def isolated_workdir(tmp_path: Path) -> Iterator[None]:
    workdir = tmp_path / "work"
    workdir.mkdir()
    _workdirs.append(workdir)
    yield
    _workdirs.pop()


def default_workdir() -> Path:
    return _workdirs[-1] if _workdirs else Path("/nonexistent/work")


def named(engine_class: type[Any], name: str, **attrs: Any) -> Any:
    """Name and capabilities are Engine class variables. Real engines differ by class,
    so the double builds a class instead of overriding on the instance.
    """
    return type(f"{engine_class.__name__}_{name}", (engine_class,), {"name": name, **attrs})


def build_request(**overrides: Any) -> EngineRequest:
    base: dict[str, Any] = {
        "prompt": "안녕",
        "system_prompt": "시스템 지침",
        "session_id": "11111111-1111-1111-1111-111111111111",
        "resume": False,
        "model": "engine-model-x",
        "effort": "medium",
        "workdir": Path("/tmp/contract-work"),
        "readable_dirs": (Path("/tmp/read-a"), Path("/tmp/read-b")),
        "tools": ToolSelection.allow(["Read", "Grep"]),
        "trust_level": TrustLevel.GENERAL,
    }
    base.update(overrides)
    return EngineRequest(**base)
