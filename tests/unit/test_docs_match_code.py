"""Docs that restate code facts: the command table, the engine list and the app settings block."""

from __future__ import annotations

import json
import re
from pathlib import Path

from slack_cli_agent.cli import DEFAULT_COMMANDS
from slack_cli_agent.engine.registry import default_registry

REPO = Path(__file__).resolve().parents[2]
README = REPO / "README.md"
AGENT_INPUT_DOC = REPO / "docs" / "에이전트-추가-입력정보.md"
TEMPLATE = REPO / "slack-apps" / "_template.json"


def _command_table_names(text: str) -> list[str]:
    block = text.split("| 명령 | 하는 일 |", 1)[1]
    names = []
    for line in block.splitlines()[2:]:
        match = re.match(r"\| `([^`]+)` \|", line)
        if not match:
            break
        names.append(match.group(1))
    return names


def _doc_setting(text: str, key: str) -> str:
    match = re.search(rf"^\s+{key}\s+(\S+)\s*$", text, re.MULTILINE)
    assert match, f"{key} 줄이 문서에 없다"
    return match.group(1)


def test_readme_command_table_lists_every_cli_command() -> None:
    assert _command_table_names(README.read_text(encoding="utf-8")) == [c.name for c in DEFAULT_COMMANDS]


def test_readme_names_every_registered_engine() -> None:
    text = README.read_text(encoding="utf-8")
    missing = [name for name in default_registry().available() if name not in text]
    assert missing == []


def test_agent_input_doc_names_every_registered_engine() -> None:
    text = AGENT_INPUT_DOC.read_text(encoding="utf-8")
    row = next(line for line in text.splitlines() if "primary_engine.type" in line)
    missing = [name for name in default_registry().available() if name not in row]
    assert missing == []


def test_agent_input_doc_settings_match_template() -> None:
    settings = json.loads(TEMPLATE.read_text(encoding="utf-8"))["settings"]
    text = AGENT_INPUT_DOC.read_text(encoding="utf-8")
    assert _doc_setting(text, "interactivity") == str(settings["interactivity"]["is_enabled"]).lower()
    assert _doc_setting(text, "socket_mode_enabled") == str(settings["socket_mode_enabled"]).lower()
    assert _doc_setting(text, "org_deploy_enabled") == str(settings["org_deploy_enabled"]).lower()
    assert _doc_setting(text, "token_rotation_enabled") == str(settings["token_rotation_enabled"]).lower()


def test_agent_input_doc_events_match_template() -> None:
    events = json.loads(TEMPLATE.read_text(encoding="utf-8"))["settings"]["event_subscriptions"]["bot_events"]
    text = AGENT_INPUT_DOC.read_text(encoding="utf-8")
    assert [e for e in events if e not in text] == []
