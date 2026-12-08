"""Real-CLI tests use the real HOME.

isolate_home in tests/conftest.py points HOME at a temp path. Engine CLI logins live in the real home, so
every test here would fail authentication; the real values are kept only here, to pass to the engine as
environment variables. Python-side Path.home() stays temporary, so test code still cannot write to the real home.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

# Captured when the module first loads; too late once isolate_home has applied.
_REAL_ENV = dict(os.environ)
_REAL_HOME = str(Path.home())


@pytest.fixture
def real_env() -> dict[str, str]:
    env = dict(_REAL_ENV)
    env["HOME"] = _REAL_HOME
    return env
