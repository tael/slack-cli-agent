"""Passing kind= collides with AuditLog.record(kind, **fields) and raises TypeError."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "slack_cli_agent"


@pytest.mark.slow
def test_no_audit_record_call_passes_kind_keyword() -> None:
    bad = []
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "record" and node.args):
                continue
            first = ast.unparse(node.args[0])
            if "IncidentKind" not in first:
                continue
            if any(k.arg == "kind" for k in node.keywords):
                bad.append(f"{path.name}:{node.lineno}")
    assert bad == []
