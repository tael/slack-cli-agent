"""Tool-start hook: appends the name of the tool about to run to a log file.

Runs inside the engine's own subprocess, once per tool call, not in the
bot process. The bot only reads the file it writes (ProgressLogReader),
so the two sides share nothing but the path and the one-line format:

    {"tool": "Read", "label": "<text shown on the card>"}

"label" is present only when call_label() can name the target of the call.

Standalone and import-free beyond the standard library on purpose — it is
invoked as ``<python> <this file> <log path>``, so anything it imported
from the package would have to be importable from the engine's own
environment, which is a deliberately minimal allowlist (engine/environment.py).

Never fails the tool call. A hook returning nonzero is reported to the
engine as a hook error and shows up in the answer, so every failure path
here ends in exit 0 — progress display is cosmetic and must not change
what the engine does.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

#: Absolute path to this file, for the engine adapter that builds the
#: hook command. Taken from __file__ rather than assembled from the
#: package layout so moving the module can't leave a stale path behind.
HOOK_SCRIPT = Path(__file__).resolve()


def append_tool(log_path: Path, tool_name: str) -> None:
    """Appends one tool name in the format ProgressLogReader expects.

    Also called in-process by EngineRunner for engines that stream their own
    events (engine/stream.py), so the two writers share one format definition.
    Silent on any write failure -- progress display is cosmetic.
    """
    if not tool_name:
        return
    try:
        # Append mode with one write call per line: several tool calls can
        # overlap when the engine runs them in parallel, and a read-modify-write
        # would lose lines.
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"tool": tool_name}, ensure_ascii=False) + "\n")
    except OSError:
        return


#: Longest label written to the log, in characters.
LABEL_MAX = 40
_NAME_MAX = 28
_COMMAND_MAX = 4000

#: Programs shown by name when no rule describes the command. Anything else stays
#: unnamed so an arbitrary command, path or secret never reaches Slack.
SHOWN_PROGRAMS = frozenset({
    "gh", "python", "python3", "uv", "pip", "npm", "node", "make", "docker",
    "kubectl", "ruff", "mypy", "cargo", "go", "terraform",
})
_GIT_SUBCOMMANDS = frozenset({
    "add", "branch", "checkout", "cherry-pick", "clone", "commit", "diff", "fetch", "grep", "log", "merge",
    "pull", "push", "rebase", "reset", "show", "stash", "status", "switch", "tag", "worktree",
})
_SHELLS = frozenset({"bash", "sh", "zsh"})
_PYTHONS = frozenset({"python", "python3"})
_READERS = frozenset({"cat", "head", "tail", "less", "sed"})
_FILE_FINDERS = frozenset({"ls", "find", "fd"})
_TEXT_FINDERS = frozenset({"grep", "rg"})
#: Words before the program itself: shell keywords and commands that run another command.
_PREFIX_WORDS = frozenset({
    "do", "then", "else", "if", "while", "until", "!", "{", "sudo", "env", "nohup", "time", "exec", "command",
})
_TEST_COMMANDS = frozenset({
    ("npm", "test"), ("npm", "run", "test"), ("cargo", "test"), ("go", "test"), ("make", "test"),
    ("checks.sh", "test"), ("checks.sh", "test-fast"),
})
_GH_PR = {"create": "PR 만드는 중", "merge": "PR{n} 머지 중", "edit": "PR{n} 수정 중", "comment": "PR{n} 댓글 쓰는 중"}
_GH_ISSUE = {
    "create": "이슈 등록 중", "edit": "이슈{n} 수정 중", "close": "이슈{n} 닫는 중", "comment": "이슈{n} 댓글 쓰는 중",
}
#: gh options that take no value, so a number after one is still the PR or issue number.
_GH_FLAGS = frozenset({
    "--admin", "--auto", "--comments", "--delete-branch", "--fail-fast", "--merge", "--rebase", "--squash",
    "--watch", "--web",
})
#: curl options whose value may itself be a URL but is not the address being opened.
_CURL_VALUE_OPTIONS = frozenset({
    "-H", "--header", "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--json", "-F", "--form",
    "--form-string", "-u", "--user", "-e", "--referer", "-x", "--proxy", "-A", "--user-agent", "-b", "--cookie",
})

_HEREDOC = re.compile(r"(<<-?\s*(['\"]?)(\w+)\2[^\n]*\n).*?^\s*\3[ \t]*$", re.DOTALL | re.MULTILINE)
_COMMENT_LINE = re.compile(r"^\s*#.*$", re.MULTILINE)
_ASSIGNMENT = re.compile(r"^\w+=")
_COUNT = re.compile(r"^[+-]?\d+[a-zA-Z]?$")
_REF_URL = re.compile(r"^https://github\.com/[^/]+/[^/]+/(?:pull|issues)/(\d{1,7})(?:\D|$)")
_NAME = re.compile(r"^[\w.+ ()-]+$")
_HOST = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)+$")
_PRIVATE_HOST = re.compile(r"^[\d.]+$|\.(?:local|lan|internal|home|arpa|ts\.net)$")
_SENSITIVE_NAME = re.compile(
    r"secret|token|passw|credential|\.env|\.pem|\.key|\.p12|id_rsa|id_ed25519"
    r"|xox[a-z]-|gh[a-z]_|github_pat|\bsk-|akia|eyj|aiza"
    r"|\d{9,}|\d{6}-\d{7}|\d{2,3}-\d{3,4}-\d{4}",
    re.IGNORECASE,
)
#: A run this long mixing letters and digits is an identifier or a key, not a readable name.
_OPAQUE = re.compile(r"(?=[A-Za-z]*\d)(?=\d*[A-Za-z])[A-Za-z0-9]{20,}")


def _safe_name(value: Any) -> str:
    """The value when it is a plain readable name, shortened in the middle, else ""."""
    name = value.strip() if isinstance(value, str) else ""
    if not _NAME.match(name) or _SENSITIVE_NAME.search(name) or _OPAQUE.search(name):
        return ""
    if len(name) <= _NAME_MAX:
        return name
    return f"{name[:_NAME_MAX - 11]}…{name[-10:]}"


def _skill_label(value: Any) -> str:
    name = _safe_name(value.rsplit(":", 1)[-1]) if isinstance(value, str) else ""
    return f"{name} 스킬 읽는 중" if name else ""


def _file_label(path: Any, action: str) -> str:
    """Label of a file by its name; a SKILL.md is named by its skill when it is read."""
    if not isinstance(path, str) or not path:
        return ""
    parts = path.rsplit("/", 2)
    if parts[-1] == "SKILL.md" and len(parts) > 1 and action == "읽는":
        return _skill_label(parts[-2])
    name = _safe_name(parts[-1])
    return f"{name} {action} 중" if name else ""


def _url_label(url: Any) -> str:
    """Names the host only: user info, port, path and query never leave this function."""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return ""
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return "웹 주소 확인 중"
    if host == "localhost" or ":" in host or _PRIVATE_HOST.search(host):
        return "내부 서버 확인 중"
    if not _HOST.match(host) or len(host) > _NAME_MAX or _SENSITIVE_NAME.search(host) or _OPAQUE.search(host):
        return "웹 주소 확인 중"
    return f"{host} 확인 중"


def _segments(command: str) -> list[list[str]]:
    """The simple commands of a shell line as word lists, without heredoc bodies.

    A redirect stays as its own word. Parsing stops at an unclosed quote and
    keeps what came before it.
    """
    source = _COMMENT_LINE.sub("", _HEREDOC.sub(r"\1", command)).replace("\\\n", " ")[:_COMMAND_MAX]
    lexer = shlex.shlex(source, posix=True, punctuation_chars="();<>|&\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    segments: list[list[str]] = [[]]
    try:
        for word in lexer:
            if word and not set(word) - set("();|&\n"):
                segments.append([])
            else:
                segments[-1].append(word)
    except ValueError:
        pass
    return [segment for segment in segments if segment]


def _strip_prefix(words: list[str]) -> list[str]:
    """Drops assignments, shell keywords and wrappers in front of the program."""
    index = 0
    while index < len(words):
        word = words[index]
        if word == "timeout":
            index += 2
        elif word == "uv" and words[index + 1:index + 2] == ["run"]:
            index += 2
            while words[index:index + 1] and words[index].startswith("-"):
                index += 1
        elif word in _PREFIX_WORDS or _ASSIGNMENT.match(word):
            index += 1
        else:
            break
    return words[index:]


def _gh_number(args: list[str]) -> str:
    """The PR or issue number in gh arguments, skipping numbers that are option values."""
    for previous, word in pairwise(args[1:]):
        if previous.startswith("-") and previous not in _GH_FLAGS and "=" not in previous:
            continue
        if found := _REF_URL.match(word):
            return found[1]
        if re.fullmatch(r"[0-9]{1,7}", word):
            return word
    return ""


def _gh_label(args: list[str]) -> str:
    kind, action = [*args, "", ""][:2]
    if kind in {"run", "api"}:
        return "CI 실행 확인 중" if kind == "run" else "깃헙 조회 중"
    if kind not in {"pr", "issue"}:
        return ""
    number = _gh_number(args)
    ref = f" #{number}" if number else ""
    if kind == "pr":
        return _GH_PR.get(action, "PR{n} 확인 중").format(n=ref)
    return _GH_ISSUE.get(action, "이슈{n} 조회 중").format(n=ref)


def _curl_label(args: list[str]) -> str:
    previous = ""
    for word in args:
        if previous not in _CURL_VALUE_OPTIONS and (label := _url_label(word)):
            return label
        previous = word
    return "웹 주소 확인 중"


def _reader_label(program: str, args: list[str]) -> str:
    """Label for cat, head, tail, less and sed; a cat redirect without a source file is a write."""
    files: list[str] = []
    for index, word in enumerate(args):
        if word and not set(word) - set("<>&"):
            if program == "cat" and not files and word in {">", ">>"}:
                return _file_label("".join(args[index + 1:index + 2]), "작성")
            break
        if not word.startswith("-") and not _COUNT.match(word):
            files.append(word)
    if program == "sed":
        in_place = any(word.startswith("-i") for word in args)
        return _file_label(files[-1], "수정" if in_place else "읽는") if len(files) > 1 else ""
    return _file_label(files[0], "읽는") if files else ""


def _script_label(args: list[str]) -> str:
    """Label for the script file an interpreter runs."""
    script = next((word for word in args if not word.startswith("-")), "")
    if script.endswith("/subs.sh"):
        return "영상 자막·정보 가져오는 중"
    found = re.search(r"/skills/(?:installed/|plugin/skills/)?([^/]+)/scripts/", script)
    if found and (name := _safe_name(found[1])):
        return f"{name} 스킬 실행 중"
    name = _safe_name(script.rsplit("/", 1)[-1]) if script.endswith(".py") else ""
    return f"{name} 실행 중" if name else ""


def _interpreter_label(program: str, args: list[str], depth: int) -> str:
    flag = args[0] if args else ""
    if program in _SHELLS and re.fullmatch(r"-[a-z]*c", flag):
        return _command_label(args[1], depth + 1) if len(args) > 1 and depth == 0 else ""
    if program in _PYTHONS and "-m" in args[:3]:
        return "테스트 실행 중" if args[args.index("-m") + 1:][:1] == ["pytest"] else ""
    return "" if flag == "-c" else _script_label(args)


def _program_label(words: list[str], depth: int) -> str:
    """Label that says what one simple command works on, or "" when no rule matches."""
    program, args = words[0].rsplit("/", 1)[-1], words[1:]
    if program == "pytest" or any((program, *args[:size]) in _TEST_COMMANDS for size in (1, 2)):
        return "테스트 실행 중"
    if program in {"yt-dlp", "youtube-dl", "subs.sh"}:
        return "영상 자막·정보 가져오는 중"
    if program == "gh":
        return _gh_label(args)
    if program in {"curl", "wget"}:
        return _curl_label(args)
    if program in _READERS:
        return _reader_label(program, args)
    if program in _SHELLS or program in _PYTHONS:
        return _interpreter_label(program, args, depth)
    return _script_label(words) if "/skills/" in words[0] else ""


def _generic_label(words: list[str]) -> str:
    """Label that names only the program, for a command no rule describes."""
    program = words[0].rsplit("/", 1)[-1]
    if program in _TEXT_FINDERS:
        return "코드 찾는 중"
    if program in _FILE_FINDERS:
        return "파일 찾는 중"
    if program == "git":
        sub = next((word for word in words[1:] if word in _GIT_SUBCOMMANDS), "")
        return f"git {sub} 실행 중" if sub else "git 실행 중"
    return f"{program} 실행 중" if program in SHOWN_PROGRAMS else ""


def _command_label(command: Any, depth: int = 0) -> str:
    """Label of the first command a rule describes, else of the first named program, else ""."""
    if not isinstance(command, str):
        return ""
    generic = ""
    for segment in _segments(command):
        words = _strip_prefix(segment)
        if not words:
            continue
        if label := _program_label(words, depth):
            return label
        generic = generic or _generic_label(words)
    return generic


def call_label(tool_name: str, tool_input: Any) -> str:
    """Korean label naming what the call works on, or "" to keep the tool's fixed label.

    Built only from names that pass _safe_name or _url_label, so header values,
    query strings and arguments no rule covers never reach the log.
    """
    if not isinstance(tool_input, dict):
        return ""
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if tool_name == "Bash":
        label = _command_label(tool_input.get("command"))
    elif tool_name == "Skill":
        label = _skill_label(tool_input.get("skill"))
    elif tool_name == "WebFetch":
        label = _url_label(tool_input.get("url"))
    else:
        action = {"Read": "읽는", "Edit": "수정", "NotebookEdit": "수정", "Write": "작성"}.get(tool_name)
        label = _file_label(path, action) if action else ""
    return label[:LABEL_MAX]


def step_label(transcript_path: str) -> str:
    """Label like "2/5 <step title>" for the step ledger's running step (guard/plan_steps
    ``<transcript>.plan.steps.json``), else "".
    """
    if not transcript_path:
        return ""
    try:
        ledger = json.loads(Path(transcript_path + ".plan.steps.json").read_text(encoding="utf-8"))
        steps = [s for s in ledger.get("steps") or [] if isinstance(s, dict)]
    except (OSError, ValueError, AttributeError):
        return ""
    if ledger.get("status") != "active":
        return ""
    for step in steps:
        if step.get("status") == "running":
            return f"{step.get('n')}/{len(steps)} {step.get('do', '')}"[:120]
    return ""


def worker_fields(data: dict[str, Any]) -> dict[str, str]:
    """agent_id, agent_type and description of the subagent that made the call.

    Empty for a main-session call, which carries no agent_id. The description
    comes from the subagent's meta.json beside the session transcript.
    """
    agent_id = str(data.get("agent_id") or "")
    if not agent_id:
        return {}
    fields = {"agent_id": agent_id}
    agent_type = str(data.get("agent_type") or "")
    description = ""
    transcript = str(data.get("transcript_path") or "")
    if transcript.endswith(".jsonl"):
        name = f"agent-{agent_id.removeprefix('agent-')}.meta.json"
        meta_path = Path(transcript[: -len(".jsonl")]) / "subagents" / name
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            agent_type = agent_type or str(meta.get("agentType") or "")
            description = str(meta.get("description") or "")
        except (OSError, ValueError, AttributeError):
            pass
    if agent_type:
        fields["agent_type"] = agent_type
    if description:
        fields["description"] = description
    return fields


def record(log_path: Path, payload: str) -> None:
    """Appends one tool name from a hook payload, with the running step's
    label when a step ledger has one, and the worker fields when a subagent
    made the call. Silent on anything unreadable."""
    try:
        data = json.loads(payload or "{}")
        tool_name = data.get("tool_name") or ""
        step = step_label(str(data.get("transcript_path") or ""))
        worker = worker_fields(data)
        label = "" if step else call_label(tool_name, data.get("tool_input"))
    except (json.JSONDecodeError, AttributeError, TypeError):
        return
    if not tool_name:
        return
    if not step and not worker and not label:
        append_tool(log_path, tool_name)
        return
    entry = {
        "tool": tool_name, **({"step": step} if step else {}), **({"label": label} if label else {}), **worker,
    }
    try:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        return


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        return 0
    try:
        record(Path(argv[1]), sys.stdin.read())
    except Exception:  # noqa: BLE001 - see module docstring: never fail the tool call
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
