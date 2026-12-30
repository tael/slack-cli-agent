"""PreToolUse guard: the owner's payment-delegation files and the payment keychain items.

The expected-values file of a gated payment command lives outside the bot state directory
and only the owner edits it. The model runs as the same macOS user as the owner, so file
permissions alone cannot stop a model-written edit; this guard is the last block.
What counts as protected comes from settings.payment_guard (guard/payment_config); this
file names no service. It denies, on every turn including the owner's:

* a Write/Edit/MultiEdit whose target is a protected path or its directory, or a script
  body that names it;
* a Bash segment that names a protected path, except a read-only git or search head,
  and any redirect into it;
* a gated-command call that sets the environment or a command that deletes, moves or
  rewrites that command's failure record or lock;
* a Bash command that names a protected keychain service, and keychain dumps or
  unnamed generic-password lookups that could return it (these two need no setting).

String-built paths and encoded commands are not seen here. Never fails the tool
call -- every path here ends in exit 0.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit, payment_config
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, payment_config

Config = payment_config.PaymentGuardConfig

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "payment_secret_guard"

MARKER = "[결제 위임 보호]"

_KEYCHAIN_DUMP = re.compile(r"\bsecurity\b[^\n;|&]*\b(?:dump-keychain|export)\b")
# Wide match on purpose: shell keywords and wrappers make command position open-ended.
# Group 1 is the text between "security" and "find-"; group 2 is the arguments.
# The lookahead makes finditer test every "security", so a literal match cannot hide a later call.
# Group 2 stops at substitutions so a nested -s does not excuse the outer lookup.
_KEYCHAIN_FIND = re.compile(
    r"(?=\bsecurity\b([^\n;|&]*?)\bfind-(?:generic|internet)-password\b([^\n;|&$`()]*))"
)
# Linux keyrings: every lookup is denied, there is no named-service form that is safe to allow.
_LINUX_KEYRING = re.compile(
    r"(?<![\w-])secret-tool\s+(?:\S+\s+)*?lookup\b|(?<![\w-])keyring(?:\.py)?\s+(?:\S+\s+)*?get\b"
    r"|-m\s+keyring\s+(?:\S+\s+)*?get\b"
)
_REGEX_SPACE = re.compile(r"(?:\\{1,2}s|\[[^\]\n]*\])[+*?]?")
# A mapping key ("security": {"find-...). As a shell word the colon makes it another command name.
_MAPPING_KEY = re.compile(r"""["']:[ \t]*[\[{(]?[ \t]*["']""")

#: Tells whether a named item exists without printing it.
EXISTS_COMMAND = "security find-generic-password -s <서비스> >/dev/null 2>&1 && echo 있음"
_LISTING_RULES = frozenset({"keychain_dump", "keychain_unnamed_lookup"})


def _is_find_lookup(match: re.Match[str]) -> bool:
    # Only a regex literal (security\s+find-..., security[ \t]+find-...) or a mapping key is text, not a lookup.
    # Quotes, parens and backticks around "security" still run the command.
    # Anything else between the words, including escapes or brackets in arguments, is a real call.
    between = match.group(1)
    return _REGEX_SPACE.fullmatch(between) is None and _MAPPING_KEY.fullmatch(between) is None
# The quoted form is an argv list element: ['security', ..., '-s', name].
_SERVICE_FLAG = re.compile(r"""(?:^|\s)(?:-s|--service)\b|(['"])(?:-s|--service)\1""")
_REVEAL = re.compile(r"(?:secret|secure)-reveal", re.IGNORECASE)
_STATE_READ_HEADS = frozenset({"git", "grep", "rg", "cat", "ls", "stat", "head", "tail"})
#: Heads that only read text; a path as their argument is not a write.
_READ_HEADS = frozenset({"git", "grep", "rg"})
_SCRIPT_SUFFIX = frozenset({".py", ".sh", ".zsh", ".bash", ".mjs", ".js", ".ts", ".rb", ".pl"})

def _command_hint(config: Config) -> str:
    return f"`browser.mjs {config.gated_commands[0]}`" if config.gated_commands else "승인된 결제 명령"


def reason_file(config: Config) -> str:
    return (
        MARKER + " 결제 위임 기대값 파일(소유자 전용)은 이 봇이 읽거나 쓰거나 옮기지 않는다. "
        f"소유자가 자기 터미널에서만 고친다. 결제는 {_command_hint(config)} 명령이 이 파일을 대조해 처리하니 "
        "그 명령으로 진행하고, 파일 변경이 꼭 필요할 때만 소유자에게 필요한 변경을 알린다"
    )


def reason_pin(config: Config) -> str:
    return (
        MARKER + " 결제 비밀번호 키체인 항목은 조회·노출하지 않는다. 결제 명령이 실행 안에서만 읽는다. "
        f"PIN 은 {_command_hint(config)} 으로 넣고, 다른 비밀번호는 `type --secret-keychain <프로필>/<서비스>` 로 "
        "입력하며, 키체인에 없으면 `slack-cli-agent secure-input` 으로 소유자에게 받아 저장한다"
    )


def reason_listing(config: Config) -> str:
    return (
        reason_pin(config) + f". 항목이 있는지는 이름을 정해 `{EXISTS_COMMAND}` 으로 확인한다. "
        "이름 후보가 여러 개면 반복문으로 확인하고, 항목 목록은 조회하지 않는다"
    )


def reason_keypad(config: Config) -> str:
    name = config.gated_commands[0] if config.gated_commands else "결제 명령"
    return (
        MARKER + f" {name} 은 환경값을 바꿔 부르지 않고, 실패 기록과 잠금 파일은 소유자만 건드린다. "
        f"환경값 없이 {_command_hint(config)} 을 그대로 다시 부르고, 실패 기록 때문에 거부되면 "
        "소유자가 그 파일을 지워야 하니 그 사실만 알린다"
    )


def _targets(tool_input: dict[str, object]) -> list[str]:
    paths = [tool_input.get("file_path"), tool_input.get("notebook_path"), tool_input.get("path")]
    return [p for p in paths if isinstance(p, str)]


def _written_text(tool_input: dict[str, object]) -> str:
    parts = [tool_input.get("content"), tool_input.get("new_string")]
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        parts.extend(e.get("new_string") for e in edits if isinstance(e, dict))
    return "\n".join(p for p in parts if isinstance(p, str))


def _edit_rule(tool_input: dict[str, object], config: Config) -> str | None:
    owner_path = payment_config.literal_pattern(config.protected_paths)
    pin_item = payment_config.literal_pattern(config.protected_keychain_services)
    targets = _targets(tool_input)
    if owner_path is not None and any(owner_path.search(p) for p in targets):
        return "owner_file_write"
    if targets and Path(targets[0]).suffix.lower() in _SCRIPT_SUFFIX:
        text = _written_text(tool_input)
        if owner_path is not None and owner_path.search(text):
            return "script_names_owner_file"
        if pin_item is not None and pin_item.search(text):
            return "script_names_pin_item"
    return None


def _bash_file_rule(command: str, config: Config) -> str | None:
    owner_path = payment_config.literal_pattern(config.protected_paths)
    redirect = payment_config.redirect_pattern(config.protected_paths)
    if owner_path is None or redirect is None:
        return None
    if redirect.search(command):
        return "owner_file_redirect"
    for segment in hookkit.split_segments(hookkit.strip_heredocs(command)):
        if not owner_path.search(segment):
            continue
        tokens = hookkit.words(segment)
        head = tokens[0].rsplit("/", 1)[-1] if tokens else ""
        if head not in _READ_HEADS:
            return "owner_file_command"
    return None


def _keypad_rule(command: str, config: Config) -> str | None:
    gated = payment_config.marker_pattern(config.gated_commands)
    env_override = payment_config.env_override_pattern(config.env_override_names)
    if gated is not None and gated.search(command) and env_override.search(command):
        return "keypad_env_override"
    state = payment_config.marker_pattern(config.command_state_markers)
    if state is None:
        return None
    for segment in hookkit.split_segments(hookkit.strip_heredocs(command)):
        if not state.search(segment):
            continue
        tokens = hookkit.words(segment)
        head = tokens[0].rsplit("/", 1)[-1] if tokens else ""
        if head not in _STATE_READ_HEADS or re.search(r">\s*\S", segment):
            return "keypad_state_tamper"
    return None


def _pin_rule(command: str, config: Config) -> str | None:
    pin_item = payment_config.literal_pattern(config.protected_keychain_services)
    if pin_item is not None and pin_item.search(command):
        return "pin_item_named"
    if _KEYCHAIN_DUMP.search(command):
        return "keychain_dump"
    if _LINUX_KEYRING.search(command):
        return "linux_keyring_lookup"
    for match in _KEYCHAIN_FIND.finditer(command):
        if _is_find_lookup(match) and not _SERVICE_FLAG.search(match.group(2)):
            return "keychain_unnamed_lookup"
    if _REVEAL.search(command) and re.search(r"\bpin\b", command, re.IGNORECASE):
        return "reveal_pin"
    return None


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    config = Config.from_env(call.env)
    if call.tool_name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        rule = _edit_rule(call.tool_input, config)
        if rule is None:
            return None
        deny = reason_pin(config) if rule == "script_names_pin_item" else reason_file(config)
        return hookkit.GuardResult(deny=deny, rule_id=rule)
    if call.tool_name != "Bash":
        return None
    command = str(call.tool_input.get("command") or "")
    rule = _bash_file_rule(command, config)
    if rule is not None:
        return hookkit.GuardResult(deny=reason_file(config), rule_id=rule)
    rule = _keypad_rule(command, config)
    if rule is not None:
        return hookkit.GuardResult(deny=reason_keypad(config), rule_id=rule)
    rule = _pin_rule(command, config)
    if rule is not None:
        deny = reason_listing(config) if rule in _LISTING_RULES else reason_pin(config)
        return hookkit.GuardResult(deny=deny, rule_id=rule)
    return None


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
