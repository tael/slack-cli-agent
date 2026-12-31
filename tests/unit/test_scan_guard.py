"""PreToolUse scan_guard: a scan of all of disk, home or ~/Library is denied or pruned."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import scan_guard


class TestScanGuard:
    def test_rg_whole_home_scan_is_rejected_even_when_excluding_library(self, tmp_path: Path) -> None:
        """Blocks the slow command against the real account home even in a dedicated HOME environment."""
        log_path = tmp_path / hookkit.GUARD_LOG_FILE
        payload = {
            "tool_name": "Bash",
            "session_id": "sg-wide-rg",
            "cwd": "/Users/Shared/guchipachi-work",
            "tool_input": {
                "command": (
                    f"rg -n 'goal_unfinished' {scan_guard.HOME} --glob '*.py' "
                    "--glob '!Library/**' --glob '!**/.git/**' 2>/dev/null | head -80"
                ),
            },
        }
        result, proc = run_hook(
            scan_guard.HOOK_SCRIPT, payload, {"SCA_STATE_DIR": str(tmp_path)}
        )
        assert proc.returncode == 0
        assert result is not None
        hook_out = result["hookSpecificOutput"]
        assert hook_out["permissionDecision"] == "deny"
        assert "홈 전체" in hook_out["permissionDecisionReason"]
        assert "699.6" not in hook_out["permissionDecisionReason"]
        assert len(log_path.read_text(encoding="utf-8").strip().splitlines()) == 1

    def test_find_root_full_scan_rewritten_with_prune_and_one_log_line_left(self, tmp_path: Path) -> None:
        log_path = tmp_path / hookkit.GUARD_LOG_FILE
        payload = {
            "tool_name": "Bash",
            "session_id": "sg-1",
            "cwd": "/tmp",
            "tool_input": {"command": "find / -iname 'channels.json'"},
        }
        result, proc = run_hook(
            scan_guard.HOOK_SCRIPT, payload, {"SCA_STATE_DIR": str(tmp_path)}
        )
        assert proc.returncode == 0
        assert result is not None
        hook_out = result["hookSpecificOutput"]
        # Runs as-is via the -prune rewrite instead of being denied.
        denied = hook_out.get("permissionDecision") == "deny"
        rewritten = "updatedInput" in hook_out
        assert denied or rewritten
        if rewritten:
            assert "/" in hook_out["updatedInput"]["command"] or "-prune" in hook_out["updatedInput"]["command"]
        assert log_path.exists()
        assert len(log_path.read_text(encoding="utf-8").strip().splitlines()) == 1

    def test_find_without_protected_path_passes_through(self, tmp_path: Path) -> None:
        log_path = tmp_path / hookkit.GUARD_LOG_FILE
        payload = {
            "tool_name": "Bash",
            "session_id": "sg-2",
            "cwd": "/tmp",
            "tool_input": {"command": "find /tmp -maxdepth 2 -name 'x.txt'"},
        }
        result, proc = run_hook(
            scan_guard.HOOK_SCRIPT, payload, {"SCA_STATE_DIR": str(tmp_path)}
        )
        assert proc.returncode == 0
        assert result is None
        assert not log_path.exists()


_PRUNED = "-prune"


@pytest.mark.parametrize(
    ("segment", "cwd", "expected"),
    [
        ("find / -name x", "/tmp", ("rewrite", ["find / '('", _PRUNED, "-print"])),
        ("find / -maxdepth 2 -name x", "/tmp", None),
        ("find / -maxdepth 3 -name x", "/tmp", ("rewrite", [_PRUNED])),
        ("find /Users -maxdepth 1 -name x", "/tmp", None),
        ("find /Users -name x", "/tmp", ("rewrite", ["find /Users '('", _PRUNED])),
        (f"find {scan_guard.HOME} -name x", "/tmp", ("rewrite", [_PRUNED])),
        (f"find {scan_guard.HOME}/Library/Messages -name x", "/tmp", ("deny", "~/Library")),
        (f"find {scan_guard.HOME}/Library/Logs -name x", "/tmp", None),
        ("find /tmp -name x", "/tmp", None),
        ("find . -name x", "/", ("rewrite", ["find / '('", _PRUNED])),
        ("find . -name x", "/tmp", None),
        ("find . -name x", None, None),
        ("sudo find / -name x", "/tmp", ("deny", "감싼")),
        ("xargs find / -name x", "/tmp", ("deny", "감싼")),
        ("find / -name x -delete", "/tmp", ("deny", "후위 순회")),
        ("find -d / -name x", "/tmp", ("deny", "후위 순회")),
        ("find / -depth -name x", "/tmp", ("deny", "후위 순회")),
        ("find / -name x -exec ls {} ;", "/tmp", ("rewrite", [_PRUNED, "-exec"])),
        ("timeout 5 find / -name x", "/tmp", ("rewrite", ["timeout 5 find / '('"])),
        ("ls /", "/tmp", None),
    ],
)
def test_rewrite_find_case(segment: str, cwd: str | None, expected: tuple[str, object] | None) -> None:
    result = scan_guard.rewrite_find(segment, cwd)
    if expected is None:
        assert result is None
        return
    assert result is not None
    kind, detail = expected
    if kind == "deny":
        assert result[0] == "DENY"
        assert isinstance(detail, str) and detail in str(result[1])
        return
    new_command, excluded = result
    assert new_command != "DENY"
    assert isinstance(detail, list)
    for piece in detail:
        assert piece in new_command, (piece, new_command)
    assert f"{scan_guard.HOME}/Library" in excluded
    if "-exec" in segment:
        assert not new_command.endswith("-print")


def _bash(command: str, cwd: str = "/tmp") -> dict[str, Any]:
    return {"tool_name": "Bash", "session_id": "sg", "cwd": cwd, "tool_input": {"command": command}}


@pytest.mark.parametrize(
    "command",
    [
        "python3 -c \"print('find / -name x')\"",
        "echo 'grep -r x /' > note.txt",
        "cat > run.sh <<'EOF'\nfind / -name x\nEOF",
        "cat > run.sh << EOF\ngrep -rn x /\nEOF\nchmod +x run.sh",
        "git commit -m 'find / 로 찾던 것을 고침'",
        'git commit -m "정리; find / 대신 등록 설정을 본다"',
        'echo "결과 | grep -r x / 로 찾음" >> note.txt',
    ],
)
def test_non_executing_characters_are_not_a_scan(command: str) -> None:
    result, proc = run_hook(scan_guard.HOOK_SCRIPT, _bash(command))
    assert proc.returncode == 0
    assert result is None


def test_shell_executed_heredoc_body_is_inspected() -> None:
    result, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash("bash <<'EOF'\nfind / -name x\nEOF"))
    assert result is not None
    assert _PRUNED in result["hookSpecificOutput"]["updatedInput"]["command"]


def test_find_dot_after_cd_scans_cd_path() -> None:
    result, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash("cd / && find . -name x"))
    assert result is not None
    assert "find / '('" in result["hookSpecificOutput"]["updatedInput"]["command"]


def test_recursive_grep_dot_after_cd_judged_as_cd_path() -> None:
    denied, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash("cd / && grep -rn x ."))
    assert denied is not None
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    passed, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash("cd /tmp && grep -rn x .", cwd=scan_guard.HOME))
    assert passed is None


def test_relative_path_resolves_only_dot_form_relative_to_cd() -> None:
    assert scan_guard.check_segment("grep -rn x .", "/") is not None
    assert scan_guard.check_segment("grep -rn x ../..", "/a/b") is not None
    assert scan_guard.check_segment("grep -rn Library src", scan_guard.HOME) is None
    assert scan_guard.check_segment("grep -rn x .", None) is None


CHROME = f"{scan_guard.HOME}/Library/Application Support/Google/Chrome"


@pytest.mark.parametrize(
    "command",
    [
        'rg -c "" /work/logs/worker.log >/dev/null',
        "rg -e '' /work/logs/worker.log",
        'grep -r "" /work/logs',
    ],
)
def test_empty_argument_is_not_the_filesystem_root(command: str) -> None:
    assert scan_guard.check_segment(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "rg -n /Users src/a.py",
        "rg -n -e /Users src/a.py",
        "rg --regexp /Users src",
        "rg -t py -A 3 /Users src",
        "rg -e foo -e /Users src",
        "rg -- /Users src",
        "grep -rn /Users src",
        "grep -rne /Users src",
        "grep -r --include '*.py' /Users src",
        "grep -rn src -e /Users",
        "egrep -r /Users src",
        f"rg '{CHROME}' src",
        f"rg --regexp='{CHROME}' src",
        f"grep -n '{CHROME}' src/a.py",
    ],
)
def test_path_shaped_search_pattern_is_not_a_scan_root(command: str) -> None:
    assert scan_guard.check_segment(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "rg foo /Users",
        "rg /Users /Users",
        "rg -e foo /Users",
        "rg -efoo /Users",
        "rg /Users -e foo",
        "rg --regexp=foo /Users",
        "rg -f patterns.txt /Users",
        "rg --files /Users",
        "rg -tpy foo /Users",
        "rg -- foo /Users",
        "rg -r new old /Users",
        "grep -rn foo /Users",
        "grep -rn foo src /Users",
        "grep -rne foo /Users",
        "grep -r --regex=foo /Users",
        "grep -r foo -E /Users",
        "grep -r --exclude-dir .git foo /Users",
        f"rg foo '{CHROME}'",
        f"grep -c foo '{CHROME}'",
        f"grep -f '{CHROME}' src/a.py",
    ],
)
def test_risky_search_root_is_denied_wherever_the_pattern_is(command: str) -> None:
    assert scan_guard.check_segment(command) is not None


@pytest.mark.parametrize("prog", ["echo", "printf '%s\\n'", "basename", "dirname"])
def test_text_only_command_may_name_a_protected_path(prog: str) -> None:
    result, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash(f"{prog} '{CHROME}'"))
    assert result is None


@pytest.mark.parametrize("prog", ["ls", "cat", "stat", "cp -r"])
def test_opening_command_on_protected_path_is_still_denied(prog: str) -> None:
    result, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash(f"{prog} '{CHROME}'"))
    assert result is not None


@pytest.mark.parametrize("command", [
    "ls ~/Library/Developer/CoreSimulator/Profiles",
    "ls -la ~/Library/Developer/Xcode/UserData/Provisioning\\ Profiles",
    "ls -d ~/Library/Developer/CoreSimulator/Devices/*/data/Containers/Bundle/Application/*/*.app",
    "ls ~/Library/MobileDevice",
    "ls ~/Library/Android/sdk",
])
def test_opening_a_developer_tool_folder_passes(command: str) -> None:
    result, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash(command.replace("~", scan_guard.HOME)))
    assert result is None


@pytest.mark.parametrize("command", [
    "grep -r x ~/Library/Developer",
    "ls -R ~/Library/Developer",
    "du -sh ~/Library/Developer",
    "find ~/Library/Developer -name x",
    "ls ~/Library/Developer ~/Library/Containers",
    "ls ~/Library/Developer/../Containers",
])
def test_walking_a_developer_tool_folder_is_still_denied(command: str) -> None:
    result, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash(command.replace("~", scan_guard.HOME)))
    assert result is not None


def test_denied_command_in_chain_with_echo_is_still_denied() -> None:
    result, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash(f"echo start && ls '{CHROME}' | head -3"))
    assert result is not None


VAULT = f"{scan_guard.HOME}/Library/Mobile Documents/com~example~notes/Documents/exempt"


@pytest.fixture
def vault_exempt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_guard, "TCC_EXEMPT_PATHS", (VAULT,))
    monkeypatch.setenv("SCA_TCC_EXEMPT_PATHS", VAULT)


def test_exempt_paths_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    monkeypatch.setenv("SCA_TCC_EXEMPT_PATHS", "/a/b:/c/d/")
    try:
        assert importlib.reload(scan_guard).TCC_EXEMPT_PATHS == ("/a/b", "/c/d")
        monkeypatch.delenv("SCA_TCC_EXEMPT_PATHS")
        assert importlib.reload(scan_guard).TCC_EXEMPT_PATHS == ()
    finally:
        monkeypatch.delenv("SCA_TCC_EXEMPT_PATHS", raising=False)
        importlib.reload(scan_guard)


def test_vault_recursive_scan_is_not_a_risky_root(vault_exempt) -> None:
    """An exempt path needs no dialog, so a scan rooted inside it passes."""
    assert scan_guard.risk(VAULT) is None
    assert scan_guard.risk(f"{VAULT}/Topics") is None


def test_vault_recursive_find_passes_through(vault_exempt) -> None:
    result, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash(f"find '{VAULT}' -name '*.md'"))
    assert result is None


def test_other_mobile_documents_subtree_is_still_denied(vault_exempt) -> None:
    """Exemption covers the vault only; the rest of Mobile Documents stays protected."""
    other = f"{scan_guard.HOME}/Library/Mobile Documents/com~apple~CloudDocs"
    assert scan_guard.risk(other) == ("library", -1)


def test_registered_hits_is_silent_when_the_tool_is_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SCAN_GUARD_INSTALLED_CHECK_BIN", str(tmp_path / "absent"))
    assert scan_guard.registered_hits("find / -name widget") == ""


def test_exempt_paths_set_in_the_hook_env_pass_a_scan_of_that_root(tmp_path) -> None:
    """The profile setting reaches the hook as SCA_TCC_EXEMPT_PATHS; a rooted scan then passes, others stay denied."""
    from slack_cli_agent.config.settings import RuntimeSettings
    from slack_cli_agent.engine.environment import tcc_exempt_env

    root = f"{scan_guard.HOME}/Library/Mobile Documents/com~example~notes/Documents/exempt"
    env = tcc_exempt_env(RuntimeSettings().override({"tcc_exempt_paths": [root]}).tcc_exempt_paths)
    allowed, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash(f"find '{root}' -name '*.md'"), env=env)
    assert allowed is None
    other = f"{scan_guard.HOME}/Library/Mobile Documents/com~apple~CloudDocs"
    denied, _ = run_hook(scan_guard.HOOK_SCRIPT, _bash(f"find '{other}' -name '*.md'"), env=env)
    assert denied is not None


@pytest.mark.parametrize(
    "redirection",
    [
        "> /dev/null",
        "2> /dev/null",
        ">> /tmp/out.log",
        "&> /tmp/out.log",
        "2>/dev/null",
        "2>&1",
        '> "/tmp/two words.log"',
        '> "$HOME/out.log"',
        "> /tmp/out.log 2> /tmp/err.log",
        "< /dev/null",
    ],
)
def test_rewrite_find_keeps_redirection_as_shell_syntax(redirection: str) -> None:
    result = scan_guard.rewrite_find(f"find / -name x {redirection}", "/tmp")
    assert result is not None
    new_command = result[0]
    assert isinstance(new_command, str)
    assert _PRUNED in new_command
    assert new_command.endswith(f"-print {redirection}")


@pytest.mark.parametrize("segment", ["find / > /tmp/out.log", "find > /tmp/out.log / -name x"])
def test_rewrite_find_redirection_is_not_a_find_argument(segment: str) -> None:
    result = scan_guard.rewrite_find(segment, "/tmp")
    assert result is not None
    new_command = str(result[0])
    assert new_command.endswith("-print > /tmp/out.log")
    assert "'>'" not in new_command


def test_rewrite_find_quoted_angle_bracket_stays_an_argument() -> None:
    result = scan_guard.rewrite_find("find / -name '>'", "/tmp")
    assert result is not None
    assert str(result[0]).endswith("-name '>' ')' -print")
