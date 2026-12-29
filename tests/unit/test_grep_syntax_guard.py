"""PreToolUse grep_syntax_guard: a Grep pattern or glob ripgrep cannot compile is fixed or denied before the search."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import grep_syntax_guard as guard

pytestmark = pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep is not installed")


def _grep(**tool_input: Any) -> dict[str, Any]:
    return {"tool_name": "Grep", "session_id": "gs", "tool_input": tool_input}


def _out(payload: dict[str, Any]) -> dict[str, Any] | None:
    result, proc = run_hook(guard.HOOK_SCRIPT, payload)
    assert proc.returncode == 0
    return None if result is None else dict(result["hookSpecificOutput"])


def _rg_compiles(pattern: str) -> bool:
    return guard._probe({}, pattern) == ""


class TestValidCallsUntouched:
    @pytest.mark.parametrize("pattern", [
        "foo.*bar",
        r"def \w+\(",
        "(a|b)+",
        r"\{\s*\}",
        "한글 패턴",
        "a{2,3}",
    ])
    def test_valid_regex_passes(self, pattern: str) -> None:
        assert _out(_grep(pattern=pattern, path="/tmp")) is None

    def test_valid_glob_passes(self) -> None:
        assert _out(_grep(pattern="x", glob="*.{py,md}")) is None

    def test_other_tool_is_ignored(self) -> None:
        assert _out({"tool_name": "Bash", "session_id": "gs", "tool_input": {"command": "rg 'foo('"}}) is None


class TestSyntaxErrorBecomesLiteral:
    @pytest.mark.parametrize("pattern", [
        "foo(",
        "*abc",
        "a{",
        "func(x, y",
        "+1 점 [미확인",
        "a{2,1}",
    ])
    def test_pattern_is_escaped_and_compiles(self, pattern: str) -> None:
        out = _out(_grep(pattern=pattern, path="/tmp", glob="*.py"))
        assert out is not None
        updated = out["updatedInput"]
        assert updated["pattern"] == guard.escape_literal(pattern)
        assert _rg_compiles(updated["pattern"])
        assert updated["path"] == "/tmp" and updated["glob"] == "*.py"
        assert pattern in out["additionalContext"]

    def test_escaped_pattern_matches_the_text(self) -> None:
        out = _out(_grep(pattern="foo("))
        assert out is not None
        assert re.search(out["updatedInput"]["pattern"], "call foo( now")


class TestGuardLog:
    TOKEN = "xoxb-" + "0123456789-abcdefgh"

    def test_rewrite_applies_and_no_log_field_holds_the_token(self, tmp_path: Path) -> None:
        pattern = f"{self.TOKEN}("
        call = hookkit.Call(_grep(pattern=pattern), {hookkit.STATE_DIR_ENV: str(tmp_path)})
        reply = hookkit.run_guards([hookkit.Guard(guard.NAME, guard.check)], call)
        assert reply is not None
        assert reply["hookSpecificOutput"]["updatedInput"]["pattern"] == guard.escape_literal(pattern)
        log = (tmp_path / hookkit.GUARD_LOG_FILE).read_text(encoding="utf-8")
        assert '"rule_id": "literal_fallback"' in log
        assert self.TOKEN not in log


class TestNeedsPcre:
    @pytest.mark.parametrize("pattern", [
        '"model": ?"claude-(?!opus)[a-z0-9-]+"',
        "^(?!x)",
        r"(?<=a)b",
        r"(a)\1",
    ])
    def test_denied_with_rg_p_command(self, pattern: str) -> None:
        out = _out(_grep(pattern=pattern, path="/tmp/a b.log", **{"-i": True}))
        assert out is not None
        assert out["permissionDecision"] == "deny"
        reason = out["permissionDecisionReason"]
        assert "rg -P -n -i" in reason
        assert "'/tmp/a b.log'" in reason


class TestBadGlob:
    def test_unclosed_class_is_denied(self) -> None:
        out = _out(_grep(pattern="x", glob="*.[py"))
        assert out is not None
        assert out["permissionDecision"] == "deny"
        assert "*.[py" in out["permissionDecisionReason"]


class TestEscapeLiteral:
    def test_korean_and_plain_text_unchanged(self) -> None:
        assert guard.escape_literal("한글 abc") == "한글 abc"

    def test_metacharacters_escaped(self) -> None:
        assert guard.escape_literal("a(b)*[c]{d}") == r"a\(b\)\*\[c\]\{d\}"
