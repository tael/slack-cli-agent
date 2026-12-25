from __future__ import annotations

import contextlib
import os
import sqlite3
import sys
import tempfile
import threading
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any

import pytest
import time_gate
from git_support import git_admin_prefixes
from thread_support import join_threads_started_by_test

pytest_plugins = ["engine_support"]

_CALL_CPU = pytest.StashKey[float]()
_REAL_HOME = Path.home()
_ALLOWED_PREFIXES: list[str] = []

#: Temp paths. Where TMPDIR sits under home (this bot uses `~/.shinji/tmp`), tmp_path and
#: `tempfile.mkdtemp()` both resolve under the real home, so without allowing them even isolated
#: tests are blocked as home access. Not a state directory, so opened by prefix.
_TEMP_PREFIXES = tuple({str(Path(tempfile.gettempdir())), os.path.realpath(tempfile.gettempdir())})

#: Credential variables a test would read if present in the launching shell. Tests that spawn
#: subprocesses pass `os.environ` through, so without clearing them production tokens leak into
#: tests and get printed in failure messages.
_CREDENTIAL_ENV = (
    "SLACK_BOT_TOKEN",
    "SLACK_APP_TOKEN",
    "SLACK_USER_TOKEN",
    "SLACK_SIGNING_SECRET",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
)

#: Variables the bot runtime plants in its own process. When tests run inside a bot, subprocesses
#: inherit them and judge by that bot's production values instead of the values the test set.
#: The prefixes `SCA_`, `TURN_`, `RESTART_GUARD_` are cleared wholesale via `_RUNTIME_PREFIXES`,
#: so list only variables outside those prefixes.
_RUNTIME_PREFIXES = ("SCA_", "TURN_", "RESTART_GUARD_")
_RUNTIME_ENV = (
    "RESTART_GUARD_LABELS",
    "RESTART_GUARD_SERVICES",
    "RESTART_GUARD_MARKER",
    "TURN_DEADLINE",
    "TURN_DEADLINE_MONO",
    "TURN_WRAPUP_SEC",
    "TURN_TIER",
    "POST_CHANNEL",
    "ADVISOR_CHANNELS",
    "CODE_FIRST_CHANNELS",
    "SCA_FINISH_VERIFY",
    "SCA_FINISH_VERIFY_MODEL",
    "SCA_VERIFY_NESTED",
    "SCA_FINISH_VERIFY_MAX_BLOCKS",
    "SCA_FINISH_KNOWLEDGE_FILE",
    "AGENT_DELEGATION",
)


def pytest_configure(config: pytest.Config) -> None:
    try:
        import slack_sdk  # noqa: F401
    except ModuleNotFoundError as exc:
        raise pytest.UsageError(
            f"엔진 의존성이 없는 인터프리터다 ({sys.executable}): {exc.name} 를 찾지 못했다. "
            "`uv run --no-sync python -m pytest` 로 돌린다"
        ) from exc


def _guard(event: str, args: tuple) -> None:
    if event != "open" or not _ALLOWED_PREFIXES:
        return
    target = args[0]
    if not isinstance(target, (str, bytes, os.PathLike)):
        return
    path = os.fspath(target)
    if isinstance(path, bytes):
        path = path.decode("utf-8", "replace")
    if not path.startswith(str(_REAL_HOME)):
        return
    if any(path.startswith(p) for p in _ALLOWED_PREFIXES):
        return
    raise RuntimeError(f"테스트가 실제 홈 경로를 열려고 했다: {path}")


sys.addaudithook(_guard)


@pytest.fixture(autouse=True)
def isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    from slack_cli_agent.engine.lifecycle import reset_engine_state

    repo_root = Path(__file__).resolve().parents[1]
    repo = str(repo_root)
    _ALLOWED_PREFIXES[:] = [
        repo,
        str(tmp_path),
        sys.prefix,
        sys.base_prefix,
        *_TEMP_PREFIXES,
        *git_admin_prefixes(repo_root),
    ]
    monkeypatch.setenv("HOME", str(tmp_path))
    already_written_item = {*_CREDENTIAL_ENV, *_RUNTIME_ENV}
    to_erase = [name for name in os.environ if name.startswith(_RUNTIME_PREFIXES) and name not in already_written_item]
    for name in (*_CREDENTIAL_ENV, *_RUNTIME_ENV, *to_erase):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    # The standard check of the production tree fetches the repository remote. Tests avoid the network
    # by pretending there is no git tree; that check itself is tested by passing root directly.
    monkeypatch.setattr("slack_cli_agent.preflight.code_checks._package_source_root", lambda: None)
    reset_engine_state()
    yield tmp_path
    _ALLOWED_PREFIXES.clear()


@pytest.fixture(autouse=True)
def close_sqlite_connections(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Python 3.13 and later warn about a connection collected unclosed.

    Database keeps one connection per thread and tests rarely close the database they build, so
    every connection opened during a test is closed when it ends. The thread check is off so a
    connection made in a worker thread can be closed from here.
    """
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def recording_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        kwargs.setdefault("check_same_thread", False)
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", recording_connect)
    before = set(threading.enumerate())
    yield
    if not join_threads_started_by_test(before):
        # A thread still running may be mid-query on one of these connections; leaving
        # them open leaks a file handle, closing them under it crashes the interpreter.
        return
    for conn in opened:
        with contextlib.suppress(sqlite3.Error):
            conn.close()


@pytest.fixture
def quality_rules_block(monkeypatch: pytest.MonkeyPatch) -> None:
    """The finish review's quality rules block, as before they only recorded by default."""
    monkeypatch.setenv("SCA_FINISH_QUALITY_MODE", "block")


@pytest.fixture
def database(tmp_path: Path):
    from slack_cli_agent.storage.database import Database

    db = Database(tmp_path / "state.db")
    db.migrate()
    return db


# These modules need plutil or write under /Users/Shared, which exist on macOS only.
# The ubuntu unit job skips them and the macos job in tests.yml runs them.
MACOS_ONLY_FILES = (
    "test_register_launchd.py",
    "test_cli_init.py",
    "test_slack_credentials.py",
    "test_profile_lookup.py",
)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if sys.platform == "darwin":
        return
    skip = pytest.mark.skip(reason="macOS only: plutil or /Users/Shared is required")
    for item in items:
        if item.path.name in MACOS_ONLY_FILES:
            item.add_marker(skip)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, Any, None]:
    start = time_gate.cpu_seconds()
    yield
    item.stash[_CALL_CPU] = time_gate.cpu_seconds() - start


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Generator[None, Any, None]:
    outcome = yield
    report = outcome.get_result()
    if report.when != "call" or not report.passed:
        return
    names = {mark.name for mark in item.iter_markers()}
    message = time_gate.over_budget(
        report.duration, names, time_gate.current_multiplier(), item.stash.get(_CALL_CPU, None)
    )
    if message is not None:
        report.outcome = "failed"
        report.longrepr = message
