"""PreToolUse payment_secret_guard: owner payment file and PIN keychain item."""

from __future__ import annotations

import json
from typing import Any

import pytest

from slack_cli_agent.guard import hookkit, payment_config
from slack_cli_agent.guard.pretool import payment_secret_guard

_CONFIG = {
    "protected_paths": ["acme-owner", "pay-delegation"],
    "protected_keychain_services": ["acmepay-pin"],
    "gated_commands": ["pay-pin"],
    "env_override_names": ["SCA_STATE_DIR", "BROWSER_[A-Z_]+", "HOME", "VAULT_PREFIX", "NODE_OPTIONS"],
    "command_state_markers": ["last-failure", "pay-pin/", "running.lock"],
}
_OWNER_ENV = {"TURN_ID": "C1:1.2", "SCA_OWNER_TURN": "C1:1.2", payment_config.ENV: json.dumps(_CONFIG)}
_FILE = "/srv/owner-home/.config/acme-owner/pay-delegation.json"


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
    "cp /tmp/a ~/.config/acme-owner/pay-delegation.json",
    "chmod 644 ~/.config/acme-owner/pay-delegation.json",
    "cd ~/.config/acme-owner && ls",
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
    body = "open('/x/.config/acme-owner/pay-delegation.json', 'w')"
    result = _edit("Write", file_path="/tmp/w.py", content=body)
    assert result is not None and result.rule_id == "script_names_owner_file"
    result = _edit("Write", file_path="/tmp/w.sh", content="security find-generic-password -s acme/acmepay-pin -w")
    assert result is not None and result.rule_id == "script_names_pin_item"


@pytest.mark.parametrize("command", [
    "security find-generic-password -s acme/acmepay-pin -a value -w",
    "security find-generic-password -a value -w",
    "security dump-keychain -d",
    "echo $(security find-generic-password -s 'acme/acmepay-pin' -g 2>&1)",
    "node secret-reveal.mjs pin",
])
def test_pin_keychain_lookups_are_denied(command: str) -> None:
    result = _bash(command)
    assert result is not None and result.deny.startswith(payment_secret_guard.MARKER)


@pytest.mark.parametrize("command", [
    "git log --oneline -3",
    "grep -rn pay-delegation docs",
    "security find-generic-password -s acme/other -a value -g",
    "node ~/.acme/skills/installed/browser/scripts/browser.mjs pay-pin --approved --step 1",
    "ls ~/.config/gws-tools",
    "git commit -m 'docs: acme-owner 경로 설명'",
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
    "cat > /tmp/a.py <<'E'\nREADS = {\"security\": {\"find-generic-password\", \"list-keychains\"}}\nE",
    "cat > /tmp/a.py <<'E'\nREADS = {'security':['find-internet-password']}\nE",
])
def test_mapping_key_named_security_is_not_a_lookup(command: str) -> None:
    assert _bash(command) is None


@pytest.mark.parametrize("command", [
    "cat > /tmp/a.py <<'E'\nREADS = {\"security\": {\"find-generic-password\"}}\nE\nsecurity find-generic-password -w",
    "python3 -c 'run([\"security\", \"find-generic-password\", \"-w\"])'",
])
def test_lookup_beside_or_like_a_mapping_stays_denied(command: str) -> None:
    result = _bash(command)
    assert result is not None and result.rule_id == "keychain_unnamed_lookup"


@pytest.mark.parametrize("command", ["security dump-keychain", "security find-generic-password -a value"])
def test_denied_listing_offers_an_existence_check_that_passes(command: str) -> None:
    result = _bash(command)
    assert result is not None and payment_secret_guard.EXISTS_COMMAND in result.deny
    assert _bash(payment_secret_guard.EXISTS_COMMAND.replace("<서비스>", "acme/other")) is None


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
    assert _bash("security find-generic-password -s acme/x -w") is None
    assert _bash("cd /tmp && security find-generic-password --service acme/x -w") is None


def test_ordinary_edits_pass() -> None:
    assert _edit("Write", file_path="/tmp/notes.md", content="acme-owner 문서") is None
    assert _edit("Edit", file_path="/tmp/a.py", new_string="x = 1") is None
    read = hookkit.Call({"tool_name": "Read", "tool_input": {"file_path": _FILE}}, _OWNER_ENV)
    assert payment_secret_guard.check(read) is None


@pytest.mark.parametrize("command", [
    "SCA_STATE_DIR=/tmp/x node browser.mjs pay-pin --approved --step 1",
    "HOME=/tmp/h node browser.mjs pay-pin --approved --step 1",
    "env BROWSER_HOME=/tmp/b node browser.mjs pay-pin --approved --step 1",
    "export SCA_STATE_DIR=/tmp/x; node browser.mjs pay-pin --step 1",
    "rm -f $SCA_STATE_DIR/pay-pin/last-failure.json",
    "mv last-failure.json /tmp/x",
    "echo '{}' > $SCA_STATE_DIR/pay-pin/last-failure.json",
])
def test_keypad_env_override_and_state_tamper_are_denied(command: str) -> None:
    result = _bash(command)
    assert result is not None and result.rule_id in ("keypad_env_override", "keypad_state_tamper")


def test_reading_the_failure_record_is_allowed() -> None:
    assert _bash("cat $SCA_STATE_DIR/pay-pin/last-failure.json") is None


def test_deny_reasons_name_an_alternative_path() -> None:
    config = payment_config.PaymentGuardConfig.from_mapping(_CONFIG)
    reasons = (payment_secret_guard.reason_file(config), payment_secret_guard.reason_pin(config),
               payment_secret_guard.reason_keypad(config))
    for reason in reasons:
        assert "pay-pin" in reason
    assert "--secret-keychain" in reasons[1]
    assert "secure-input" in reasons[1]


@pytest.mark.parametrize("command", [
    "secret-tool lookup service acme user me",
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


def _unconfigured(command: str) -> hookkit.GuardResult | None:
    data = {"tool_name": "Bash", "tool_input": {"command": command}}
    return payment_secret_guard.check(hookkit.Call(data, {"TURN_ID": "C1:1.2"}))


@pytest.mark.parametrize("command", [
    "security dump-keychain -d",
    "security find-generic-password -a value -w",
    "secret-tool lookup service acme user me",
    "secure-reveal pin",
])
def test_without_settings_the_nameless_rules_still_deny(command: str) -> None:
    assert _unconfigured(command) is not None


@pytest.mark.parametrize("command", [
    f"cat {_FILE}",
    f"echo x > {_FILE}",
    "security find-generic-password -s acme/acmepay-pin -w",
    "SCA_STATE_DIR=/tmp/x node browser.mjs pay-pin --step 1",
    "rm -f $SCA_STATE_DIR/pay-pin/last-failure.json",
])
def test_without_settings_no_name_is_protected(command: str) -> None:
    assert _unconfigured(command) is None


def test_unreadable_setting_counts_as_not_configured() -> None:
    assert payment_config.PaymentGuardConfig.from_env({payment_config.ENV: "{"}) == payment_config.PaymentGuardConfig()
    assert payment_config.PaymentGuardConfig.from_env({payment_config.ENV: '["x"]'}).gated_commands == ()
    assert payment_config.PaymentGuardConfig.from_mapping({"gated_commands": "pay-pin"}).gated_commands == ()


def test_config_round_trips_through_the_env_value() -> None:
    config = payment_config.PaymentGuardConfig.from_mapping(_CONFIG)
    assert payment_config.PaymentGuardConfig.from_env({payment_config.ENV: config.to_env_value()}) == config
    assert payment_config.PaymentGuardConfig().to_env_value() == ""


_ARGV_LOOKUP = (
    "cat > /tmp/q.py <<'PY'\n"
    "import subprocess\n"
    "subprocess.run(['security','find-generic-password','-s','bot/search-api','-w'])\n"
    "PY"
)


@pytest.mark.parametrize("command", [
    _ARGV_LOOKUP,
    'node -e \'run(["security", "find-generic-password", "-s", "bot/search-api", "-w"])\'',
    'security find-generic-password "--service" bot/search-api -w',
])
def test_quoted_service_flag_names_the_lookup(command: str) -> None:
    assert _bash(command) is None


@pytest.mark.parametrize("command", [
    "python3 -c \"run(['security','find-generic-password','-w'])\"",
    "python3 -c \"run(['security','find-generic-password','-a','me','-w'])\"",
])
def test_argv_lookup_without_service_is_denied(command: str) -> None:
    result = _bash(command)
    assert result is not None and result.rule_id == "keychain_unnamed_lookup"
