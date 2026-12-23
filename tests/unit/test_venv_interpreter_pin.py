"""Bot and console venvs are built with the .python-version interpreter, and the
checkout sync keeps whatever interpreter an existing venv already has."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("script", ["new-bot.sh", "register-console.sh"])
def test_venv_creation_goes_through_the_resolver(script: str) -> None:
    body = (REPO / "tools" / script).read_text(encoding="utf-8")
    assert "venv-python.sh" in body
    assert "python3 -m venv" not in body


def test_new_bot_resolves_the_interpreter_before_creating_the_slack_app() -> None:
    body = (REPO / "tools" / "new-bot.sh").read_text(encoding="utf-8")
    assert body.index("venv-python.sh") < body.index('slack-app.py" create')


@pytest.mark.parametrize("script", ["autosync.sh", "deploy.sh"])
def test_checkout_sync_keeps_the_existing_venv_interpreter(script: str) -> None:
    body = (REPO / "scripts" / script).read_text(encoding="utf-8")
    syncs = [line for line in body.splitlines() if "sync --frozen" in line]
    assert syncs
    assert all("--python" in line or "keep_python" in line for line in syncs)
    assert '.venv/bin/python"' in body.split("sync --frozen")[0] + syncs[0]
