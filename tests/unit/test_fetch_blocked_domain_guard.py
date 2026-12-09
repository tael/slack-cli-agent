"""guard/pretool/fetch_blocked_domain_guard: WebFetch-only workers and blocked hosts."""

from __future__ import annotations

from typing import Any

import pytest

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import fetch_blocked_domain_guard as g


def _agent(subagent: str, prompt: str, tool: str = "Agent") -> hookkit.Call:
    return hookkit.Call({"tool_name": tool, "tool_input": {"subagent_type": subagent, "prompt": prompt}})


@pytest.mark.parametrize("url", ["https://www.daangn.com/kr/x", "http://daangn.com/", "HTTPS://WWW.Daangn.com"])
def test_denies_fetch_only_worker_with_blocked_url(url: str) -> None:
    result = g.check(_agent("web-fetch", f"목표: {url} 본문 요약"))
    assert result is not None
    assert result.deny is not None
    assert "analyst" in result.deny
    assert "curl" in result.deny


@pytest.mark.parametrize("agent", ["analyst", "lookup"])
def test_passes_workers_that_carry_bash(agent: str) -> None:
    """lookup now carries Bash for the curl fallback, so a blocked host is its own job."""
    assert g.check(_agent(agent, "https://www.daangn.com/kr/x 를 curl 로 받는다")) is None


def test_passes_web_fetch_with_other_url() -> None:
    assert g.check(_agent("web-fetch", "https://example.com/a 와 https://notdaangn.com/")) is None


def test_passes_non_agent_call() -> None:
    data: dict[str, Any] = {"tool_name": "WebFetch", "tool_input": {"url": "https://www.daangn.com/"}}
    assert g.check(hookkit.Call(data)) is None
    assert g.check(hookkit.Call({"tool_name": "Bash", "tool_input": {"command": "curl https://daangn.com"}})) is None
