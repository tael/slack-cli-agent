"""PreToolUse Grep guard: a pattern or glob ripgrep cannot compile never reaches the search.

The Grep tool runs ripgrep without PCRE2, so a look-around, a backreference,
an unclosed group, a leading ``*`` or a stray ``{`` aborts the search before
it reads a file, and the model usually retries the same pattern. This guard
compiles the pattern with ``rg`` against an empty file first.

Behaviour
- Pattern that compiles: untouched.
- Syntax error other than look-around or backreference: rewrite the pattern
  into a literal match by escaping its metacharacters, and tell the model.
- Look-around or backreference: deny, naming the ``rg -P`` command for Bash
  that runs the same search, because no literal rewrite keeps its meaning.
- Glob that does not parse: deny with the glob quoted back.
- No ``rg`` on PATH or a probe that fails or times out: untouched.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "grep_syntax_guard"

PROBE_TIMEOUT_SEC = 3
PROBE_FAILED = 2
NEEDS_PCRE = re.compile(r"look-around|backreferences")
GLOB_ERROR = re.compile(r"error parsing glob")
META = re.compile(r"[\\.+*?()|\[\]{}^$#&~-]")

LITERAL_NOTE = (
    "[검색식 보정] 정규식으로 해석되지 않는 패턴이라 특수문자를 이스케이프해 글자 그대로 찾도록 바꿨다 "
    "(원래 패턴: {pattern}). 정규식 의미가 필요하면 문법에 맞게 다시 쓴다."
)
PCRE_REASON = (
    "[검색식 거부] Grep 도구의 ripgrep 은 look-around 와 역참조를 지원하지 않아 이 패턴은 검색 전에 실패한다. "
    "같은 검색은 Bash 로 `{command}` 를 실행한다. 또는 look-around 없이 쓰고 결과를 두 번째 검색으로 거른다."
)
GLOB_REASON = (
    "[글롭 거부] glob {glob} 이 문법 오류라 검색이 시작되지 못한다. 대괄호는 짝을 맞추고 중괄호는 "
    "{{a,b}} 꼴로 쓰거나, glob 을 빼고 path 를 좁힌다."
)


def escape_literal(pattern: str) -> str:
    return META.sub(lambda m: "\\" + m.group(0), pattern)


def _glob_of(tool_input: dict[str, object]) -> str:
    glob = tool_input.get("glob")
    return glob if isinstance(glob, str) else ""


def _probe(tool_input: dict[str, object], pattern: str) -> str:
    """The stderr of ``rg`` compiling the call, empty when it compiles or cannot be judged."""
    rg = shutil.which("rg")
    if rg is None:
        return ""
    argv = [rg, "--no-config", "-e", pattern]
    if glob := _glob_of(tool_input):
        argv += ["--glob", glob]
    if tool_input.get("multiline") is True:
        argv.append("-U")
    argv += ["--", "/dev/null"]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=PROBE_TIMEOUT_SEC, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stderr if proc.returncode == PROBE_FAILED else ""


def _pcre_command(tool_input: dict[str, object], pattern: str) -> str:
    parts = ["rg", "-P", "-n"]
    if tool_input.get("-i") is True:
        parts.append("-i")
    if glob := _glob_of(tool_input):
        parts += ["--glob", glob]
    parts += ["-e", pattern]
    path = tool_input.get("path")
    if isinstance(path, str) and path:
        parts += ["--", path]
    return shlex.join(parts)


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name != "Grep":
        return None
    tool_input = call.tool_input
    pattern = tool_input.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        return None
    error = _probe(tool_input, pattern)
    if not error:
        return None
    if GLOB_ERROR.search(error):
        glob = _glob_of(tool_input)
        return hookkit.GuardResult(
            deny=GLOB_REASON.format(glob=shlex.quote(glob)),
            rule_id="bad_glob",
            match=glob[:200],
        )
    if NEEDS_PCRE.search(error):
        return hookkit.GuardResult(
            deny=PCRE_REASON.format(command=_pcre_command(tool_input, pattern)),
            rule_id="needs_pcre",
            match=pattern[:200],
        )
    return hookkit.GuardResult(
        context=LITERAL_NOTE.format(pattern=pattern[:200]),
        updated_input={**tool_input, "pattern": escape_literal(pattern)},
        rule_id="literal_fallback",
        match=pattern[:200],
    )


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
