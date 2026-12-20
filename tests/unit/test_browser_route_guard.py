from __future__ import annotations

import json
from pathlib import Path

from slack_cli_agent.guard.pretool.browser_route_guard import find_route, load_routes


def _routes(tmp_path: Path) -> list[dict]:
    (tmp_path / "browser_routes.json").write_text(json.dumps([
        {"hosts": ["erp.example.com", "uc.example.com"], "use": "aside exec"},
    ]))
    return load_routes(tmp_path)


def test_opening_a_designated_host_in_the_browser_is_blocked(tmp_path: Path) -> None:
    routes = _routes(tmp_path)
    hit = find_route("mcp__browser__browser_navigate", {"url": "https://erp.example.com/"}, routes)
    assert hit and hit["use"] == "aside exec"
    assert find_route("mcp__browser__browser_navigate", {"url": "https://uc.example.com/#/popup?x=1"}, routes)


def test_other_hosts_or_non_browser_tools_pass(tmp_path: Path) -> None:
    routes = _routes(tmp_path)
    assert find_route("mcp__browser__browser_navigate", {"url": "https://kibana.example.com"}, routes) is None
    assert find_route("mcp__browser__browser_navigate", {"url": "https://notuc.example.com.evil.io"}, routes) is None
    assert find_route("mcp__slack__slack_search", {"query": "erp.example.com"}, routes) is None


def test_missing_config_file_passes(tmp_path: Path) -> None:
    assert load_routes(tmp_path) == []
    assert find_route("mcp__browser__browser_navigate", {"url": "https://erp.example.com"}, []) is None
