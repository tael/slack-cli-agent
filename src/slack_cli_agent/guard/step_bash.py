"""Which Bash commands pass while a plan_steps ledger step is running."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

from slack_cli_agent.guard import hookkit

ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
#: Redirects that leave no file behind.
HARMLESS_REDIRECT = re.compile(r"\d*>&\d|(?:\d*|&)>>?\s*/dev/null(?![^\s])")

#: Instead of blocking dangerous actions one by one, block everything outside the allow list while a ledger is running.
STEP_BASH_HEADS = frozenset({
    "browser.mjs", "vault.sh", "$B", "$V", "ls", "cat", "head", "tail", "grep", "rg", "wc", "echo",
    "printf", "date", "pwd", "true", "test", "[",
})


STEP_GIT_READS = frozenset({"status", "log", "diff"})


def _writes_file(segment: str) -> bool:
    """An output redirect to a file; ``2>&1`` and ``/dev/null`` are not."""
    tokens = segment.split()
    for i, token in enumerate(tokens):
        m = re.match(r"^(?:\d*|&)>>?(.*)$", token)
        if not m:
            continue
        target = m.group(1) or (tokens[i + 1] if i + 1 < len(tokens) else "")
        if not target.startswith("&") and target.strip("\"'") != "/dev/null":
            return True
    return False


def _git_read_only(args: list[str]) -> bool:
    rest = list(args)
    while rest and rest[0].startswith("-"):
        rest = rest[2:] if rest[0] in ("-C", "-c") else rest[1:]
    return bool(rest) and rest[0] in STEP_GIT_READS and not any(a.startswith("--output") for a in rest)


UPLOAD_SCRIPT_TAIL = "/skills/installed/slack-upload/scripts/slackupload.py"


def _upload_script_call(words: list[str], segment: str, state_dir: str, assigned: bool) -> bool:
    """``python3 [-I] <state dir>/skills/installed/slack-upload/scripts/slackupload.py ...`` and nothing else."""
    if assigned or "`" in segment or "$(" in segment:
        return False
    if not words or words[0].rsplit("/", 1)[-1] != "python3":
        return False
    rest = words[1:]
    if rest[:1] == ["-I"]:
        rest = rest[1:]
    if not rest:
        return False
    allowed = {"$SCA_STATE_DIR" + UPLOAD_SCRIPT_TAIL, "${SCA_STATE_DIR}" + UPLOAD_SCRIPT_TAIL}
    if state_dir.startswith("/"):
        allowed.add(state_dir.rstrip("/") + UPLOAD_SCRIPT_TAIL)
    return rest[0] in allowed


_SLEEP_DURATION = re.compile(r"\d+(?:\.\d+)?[smhd]?")
#: A sed script made only of print commands; ``w``, ``e`` and ``s`` never match.
_SED_PRINT_SCRIPT = re.compile(r"(?:\d+|\$)(?:,(?:\d+|\$))?p(?:;(?:\d+|\$)(?:,(?:\d+|\$))?p)*")


def _wait_or_print_only(words: list[str]) -> bool:
    """``sleep N`` or ``sed -n <print script> file...``: neither can act for a step."""
    head, args = words[0].rsplit("/", 1)[-1], [w for w in words[1:] if not HARMLESS_REDIRECT.fullmatch(w)]
    if head == "sleep":
        return bool(args) and all(_SLEEP_DURATION.fullmatch(a) for a in args)
    if head != "sed" or len(args) < 2 or args[0] != "-n" or not _SED_PRINT_SCRIPT.fullmatch(args[1]):
        return False
    # GNU sed reads options after operands, so a later -i would still edit in place.
    return not any(a.startswith("-") for a in args[2:])


def step_bash_ok(command: str, env: Mapping[str, str] | None = None) -> bool:
    state_dir = ((env if env is not None else os.environ).get("SCA_STATE_DIR") or "").strip()
    for segment in hookkit.split_segments(hookkit.strip_heredocs(command)):
        if _writes_file(segment):
            return False
        words = hookkit.words(segment)
        assigned = bool(words) and bool(ASSIGNMENT.match(words[0]))
        while words and ASSIGNMENT.match(words[0]):
            words = words[1:]
        if not words:
            continue
        if _upload_script_call(words, segment, state_dir, assigned) or _wait_or_print_only(words):
            continue
        head = words[0].strip("\"'")
        base = head.rsplit("/", 1)[-1]
        if base == "node" and len(words) > 1 and words[1].endswith("browser.mjs"):
            continue
        if base == "git":
            if _git_read_only(words[1:]):
                continue
            return False
        if base not in STEP_BASH_HEADS and head not in STEP_BASH_HEADS:
            return False
    return True
