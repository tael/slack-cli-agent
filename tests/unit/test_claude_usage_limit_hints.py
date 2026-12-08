"""Usage-limit phrase detection; a miss means the fallback engine is never tried."""
from __future__ import annotations

import json

import pytest

from slack_cli_agent.engine.claude import ClaudeEngine


def _payload(result: str, status=None, subtype: str = "success") -> str:
    return json.dumps({"type": "result", "subtype": subtype, "is_error": True,
                       "result": result, "api_error_status": status,
                       "session_id": "s"})


@pytest.mark.parametrize("text", [
    "You've hit your session limit · resets 11pm",
    "You've hit your weekly limit",
    "You're out of extra usage",
    "You're out of usage credits. Run /usage-credits to keep using",
    "Your org is out of usage - add funds to continue",
    "You've hit your org's monthly usage limit",
])
def test_reads_new_limit_phrase_as_limit(text: str) -> None:
    assert ClaudeEngine._limit_from_text(_payload(text)) is not None


def test_general_error_is_not_read_as_limit() -> None:
    text = "API Error: Connection refused — a firewall or proxy may be blocking it"
    assert ClaudeEngine._limit_from_text(_payload(text)) is None


def test_is_error_429_with_exit_code_0_is_also_read_as_a_limit() -> None:
    engine = ClaudeEngine.__new__(ClaudeEngine)
    stdout = _payload("API Error: 429", status=429)
    resp = ClaudeEngine.parse(engine, stdout, "", 0)
    assert resp.failure_reason == "usage_limit"
    assert engine.detect_usage_limit(resp) is not None
