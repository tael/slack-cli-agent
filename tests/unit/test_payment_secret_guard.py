"""PreToolUse payment_secret_guard: owner payment file and PIN keychain item."""

from __future__ import annotations

from typing import Any

import pytest

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import payment_secret_guard

_OWNER_ENV = {"TURN_ID": "C1:1.2", "SCA_OWNER_TURN": "C1:1.2"}
_FILE = "/srv/owner-home/.config/shinji-owner/payment-delegation.json"


def _bash(command: str) -> hookkit.GuardResult | None:
    data = {"tool_name": "Bash", "tool_input": {"command": command}}
    return payment_secret_guard.check(hookkit.Call(data, _OWNER_ENV))


def _edit(tool: str, **tool_input: Any) -> hookkit.GuardResult | None:
    return payment_secret_guard.check(hookkit.Call({"tool_name": tool, "tool_input": tool_input}, _OWNER_ENV))


@pytest.mark.parametrize("command", [
    f"echo '{{}}' > {_FILE}",
    f"echo x >> {_FILE}",
    f"tee {_FILE} < /tmp/a",
    f"cp /tmp/a {_FILE}",
    f"mv /tmp/a {_FILE}",
    f"sed -i '' 's/a/b/' {_FILE}",
    f"python3 -c \"open('{_FILE}','w').write('x')\"",
    "cp /tmp/a ~/.config/shinji-owner/payment-delegation.json",
    "chmod 644 ~/.config/shinji-owner/payment-delegation.json",
    "cd ~/.config/shinji-owner && ls",
    f"cat {_FILE}",
])
def test_owner_file_commands_are_denied_on_owner_turn(command: str) -> None:
    result = _bash(command)
    assert result is not None and result.deny.startswith(payment_secret_guard.MARKER)


@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit"])
def test_owner_file_edit_tools_are_denied(tool: str) -> None:
    result = _edit(tool, file_path=_FILE, content="{}", new_string="{}")
    assert result is not None and result.rule_id == "owner_file_write"


def test_script_that_names_owner_file_or_pin_item_is_denied() -> None:
    body = "open('/x/.config/shinji-owner/payment-delegation.json', 'w')"
    result = _edit("Write", file_path="/tmp/w.py", content=body)
    assert result is not None and result.rule_id == "script_names_owner_file"
    result = _edit("Write", file_path="/tmp/w.sh", content="security find-generic-password -s shinji/coupay-pin -w")
    assert result is not None and result.rule_id == "script_names_pin_item"


@pytest.mark.parametrize("command", [
    "security find-generic-password -s shinji/coupay-pin -a value -w",
    "security find-generic-password -a value -w",
    "security dump-keychain -d",
    "echo $(security find-generic-password -s 'shinji/coupay-pin' -g 2>&1)",
    "node secret-reveal.mjs pin",
])
def test_pin_keychain_lookups_are_denied(command: str) -> None:
    result = _bash(command)
    assert result is not None and result.deny.startswith(payment_secret_guard.MARKER)


@pytest.mark.parametrize("command", [
    "git log --oneline -3",
    "grep -rn payment-delegation docs",
    "security find-generic-password -s shinji/other -a value -g",
    "node ~/.shinji/skills/installed/browser/scripts/browser.mjs keypad-pin --approved --step 1",
    "ls ~/.config/gws-tools",
    "git commit -m 'docs: shinji-owner 경로 설명'",
])
def test_ordinary_commands_pass(command: str) -> None:
    assert _bash(command) is None


_REGEX_HEREDOC = (
    "python3 - <<'PY'\n"
    "import re\n"
    'KEYCHAIN = re.compile(r"security\\s+find-generic-password")\n'
    "print(KEYCHAIN.pattern)\n"
    "PY"
)


def test_regex_literal_in_heredoc_is_not_a_lookup() -> None:
    assert _bash(_REGEX_HEREDOC) is None
    assert _bash("echo 'security\\s+find-generic-password' | wc -c") is None


@pytest.mark.parametrize("command", [
    "security find-generic-password -w",
    "cd /tmp && security find-generic-password -a value -w",
    "true; security find-internet-password -g",
    "ls | security find-generic-password -w",
    "x=$(security find-generic-password -w)",
    "x=`security find-generic-password -w`",
    "/usr/bin/security find-generic-password -w",
    "sudo security find-generic-password -w",
    "bash -c 'security find-generic-password -w'",
    "python3 - <<'PY'\nimport re\nPY\nsecurity find-generic-password -w",
])
def test_real_unnamed_lookups_stay_denied(command: str) -> None:
    result = _bash(command)
    assert result is not None and result.rule_id == "keychain_unnamed_lookup"


@pytest.mark.parametrize("command", [
    "if security find-generic-password -w; then echo; fi",
    "for i in 1; do security find-generic-password -w; done",
    "{ security find-generic-password -w; }",
    "! security find-generic-password -w",
    "timeout 5 security find-generic-password -w",
    "sudo -u root security find-generic-password -w",
    "while true; do security find-generic-password -w; done",
    "if true; then security find-generic-password -w; fi",
    "arch -arm64 security find-generic-password -w",
    "nice -n 5 security find-generic-password -w",
    "env -i security find-generic-password -w",
    "/usr/bin/security find-internet-password -w",
    "echo $(security find-generic-password -w)",
])
def test_unnamed_lookup_in_any_command_position_is_denied(command: str) -> None:
    result = _bash(command)
    assert result is not None and result.rule_id == "keychain_unnamed_lookup"


_REGEX_LITERAL_HEREDOC = (
    "python3 - <<'PY'\n"
    'A = r"security\\\\s+find-generic-password"\n'
    'B = r"security[ \\t]+find-generic-password"\n'
    "PY"
)


@pytest.mark.parametrize("command", [
    "echo 'security\\s+find-generic-password'",
    'grep -E "security\\\\s+find-generic-password" file.py',
    "grep -E 'security[ \\t]+find-generic-password' file.py",
    _REGEX_LITERAL_HEREDOC,
])
def test_regex_literals_are_not_lookups(command: str) -> None:
    assert _bash(command) is None


@pytest.mark.parametrize("command", [
    '"/usr/bin/security" find-generic-password -w',
    "'security' find-generic-password -w",
    "$(which security) find-generic-password -w",
    "`security` find-generic-password -w",
    '"security" find-generic-password -w',
    "(security) find-generic-password -w",
    "'/usr/bin/security' find-generic-password -w",
    '"$(which security)" find-generic-password -w',
    '"security" "find-generic-password" -w',
    '"/usr/bin/security"\tfind-generic-password -w',
])
def test_quoted_or_wrapped_unnamed_lookup_is_denied(command: str) -> None:
    result = _bash(command)
    assert result is not None and result.rule_id == "keychain_unnamed_lookup"


@pytest.mark.parametrize("command", [
    "security \\find-generic-password -w",
    "security -a a\\ b find-generic-password -w",
    'security -a "a\\"b" find-generic-password -w',
    "security -l [x] find-generic-password -w",
    "security -a 'a[b]' find-generic-password -w",
    "/usr/bin/security -q \\find-internet-password -w",
])
def test_escaped_unnamed_lookup_is_denied(command: str) -> None:
    result = _bash(command)
    assert result is not None and result.rule_id == "keychain_unnamed_lookup"


@pytest.mark.parametrize("command", [
    "echo 'security\\s+find-generic-password' $(security find-generic-password -w)",
    "echo security\\s+find-generic-password security find-generic-password -w",
    'echo "security\\\\s+find-generic-password" `security find-generic-password -w`',
    "grep 'security\\s+find-generic-password' f && echo $(security find-generic-password -w)",
    "security find-generic-password -w $(security find-generic-password -s x -w)",
])
def test_lookup_after_regex_literal_is_denied(command: str) -> None:
    result = _bash(command)
    assert result is not None and result.rule_id == "keychain_unnamed_lookup"


def test_named_lookup_after_regex_literal_passes() -> None:
    assert _bash("echo 'security\\s+find-generic-password' $(security find-generic-password -s foo -w)") is None


def test_quoted_named_lookup_passes() -> None:
    assert _bash('"/usr/bin/security" find-generic-password -s foo -w') is None


def test_named_lookup_passes() -> None:
    assert _bash("security find-generic-password -s shinji/x -w") is None
    assert _bash("cd /tmp && security find-generic-password --service shinji/x -w") is None


def test_ordinary_edits_pass() -> None:
    assert _edit("Write", file_path="/tmp/notes.md", content="shinji-owner 문서") is None
    assert _edit("Edit", file_path="/tmp/a.py", new_string="x = 1") is None
    read = hookkit.Call({"tool_name": "Read", "tool_input": {"file_path": _FILE}}, _OWNER_ENV)
    assert payment_secret_guard.check(read) is None


@pytest.mark.parametrize("command", [
    "SCA_STATE_DIR=/tmp/x node browser.mjs keypad-pin --approved --step 1",
    "HOME=/tmp/h node browser.mjs keypad-pin --approved --step 1",
    "env BROWSER_HOME=/tmp/b node browser.mjs keypad-pin --approved --step 1",
    "export SCA_STATE_DIR=/tmp/x; node browser.mjs keypad-pin --step 1",
    "rm -f $SCA_STATE_DIR/keypad-pin/last-failure.json",
    "mv last-failure.json /tmp/x",
    "echo '{}' > $SCA_STATE_DIR/keypad-pin/last-failure.json",
])
def test_keypad_env_override_and_state_tamper_are_denied(command: str) -> None:
    result = _bash(command)
    assert result is not None and result.rule_id in ("keypad_env_override", "keypad_state_tamper")


def test_reading_the_failure_record_is_allowed() -> None:
    assert _bash("cat $SCA_STATE_DIR/keypad-pin/last-failure.json") is None


def test_deny_reasons_name_an_alternative_path() -> None:
    for reason in (payment_secret_guard.REASON_FILE, payment_secret_guard.REASON_PIN,
                   payment_secret_guard.REASON_KEYPAD):
        assert "keypad-pin" in reason
    assert "--secret-keychain" in payment_secret_guard.REASON_PIN
    assert "secure-input" in payment_secret_guard.REASON_PIN


@pytest.mark.parametrize("command", [
    "secret-tool lookup service coupang user me",
    "python3 -m keyring get svc user",
    "keyring get svc user",
    "echo $(keyring get svc user)",
])
def test_linux_keyring_lookups_are_denied(command: str) -> None:
    result = _bash(command)
    assert result is not None and result.rule_id == "linux_keyring_lookup"


@pytest.mark.parametrize("command", [
    "pip install keyring",
    "git log --grep keyring",
    "keyring --help",
    "secret-tool store --label x service y",
    "secret-tool search --all service x",
])
def test_linux_keyring_non_lookups_pass(command: str) -> None:
    assert _bash(command) is None
