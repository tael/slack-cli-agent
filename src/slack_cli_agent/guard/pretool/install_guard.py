"""PreToolUse guard: an install command without a prior installed-check denies.

A Bash call that installs something (brew/cargo/go/pipx/npm -g/pip/uv
tool/a release download) is denied unless the same session already ran an
``installed-check <name>`` naming it. A name installed-check already
reported as found stays denied even after the check, so a result that was
never read does not open the door either -- the only way past that is
prefixing the command with ``INSTALL_DESPITE_EXISTING=<reason>``.

Project-dependency installs (pip install -r/-e, a venv's own pip or
``python -m pip``, ``uv pip install --python <venv>``) are exempt. Each
command of a compound line is judged on its own.

Never fails the tool call -- every path here ends in exit 0.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "install_guard"

RESULT_DIR = Path(
    os.environ.get("INSTALL_GUARD_RESULT_DIR", str(Path.home() / ".cache" / "installed-check"))
)

INSTALL_PATTERNS = [
    r"\bbrew\s+(install|reinstall|upgrade)\b",
    r"\b(cargo|go)\s+install\b",
    r"\bpipx\s+install\b",
    r"\bgh\s+api\b[^|;&]*releases[^|;&]*>",
    r"\bgh\s+release\s+download\b",
    r"\bnpm\s+(install|i)\b[^|;&]*\s(-g|--global)\b",
    r"\b(pip3?|uv\s+pip)\s+install\b",
    r"\buv\s+tool\s+install\b",
    # Data downloads are not an install -- only release builds/installers.
    r"\b(curl|wget)\b[^|;&]*(releases/download|/archive/|\.dmg\b|\.pkg\b)",
]

#: A venv path segment: .venv, venv, .venv-cad, venv311 -- relative or absolute.
_VENV = r"(?:^|[\s/=])\.?venv[^\s/]*"

EXEMPT_PATTERNS = [
    r"\b(pip3?|uv\s+pip)\s+install\s+(-r|--requirement|-e|--editable)\b",
    # A venv's own pip, or its python running pip -- the install stays in that venv.
    _VENV + r"/bin/pip3?\s+install\b",
    _VENV + r"/bin/python[0-9.]*\s+-m\s+pip\s+install\b",
    # uv pip aimed at a venv interpreter.
    r"\buv\s+pip\s+install\b[^|;&]*--python[=\s]+(?:\S*/)?\.?venv[^\s/]*/",
]


def mark_dir() -> Path:
    """Where installed-check marks go. A hardcoded /tmp would put one bot's marks in
    a directory every bot shares. gettempdir() raises on a full disk, and a guard that
    raises is skipped, so TMPDIR is read first and the user cache stands in for it."""
    given = os.environ.get("INSTALL_GUARD_MARK_DIR")
    if given:
        return Path(given)
    try:
        base = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    except OSError:
        base = Path.home() / ".cache"
    return base / "slack-cli-agent-installcheck"


def _effective_text(cmd: str, depth: int = 0) -> str:
    """The commands *cmd* really runs, without heredoc bodies and quoted
    arguments that hold spaces (``grep "pip install" f`` is a search). Strings
    that ``sh -c`` or ``eval`` run are judged as commands of their own."""
    body = hookkit.strip_heredocs(cmd)
    parts = [
        " ".join(w for w in hookkit.words(seg) if not re.search(r"\s", w))
        for seg in hookkit.split_segments(body)
    ]
    if depth < 3:
        parts += [_effective_text(inner, depth + 1) for inner in hookkit.inner_shell_cmds(body)]
    return "\n".join(parts)


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name != "Bash":
        return None
    cmd = call.tool_input.get("command") or ""
    session = re.sub(r"[^A-Za-z0-9_-]", "_", str(call.data.get("session_id") or "nosession"))
    sess_dir = mark_dir() / session

    # A string like "echo installed-check" must not leave a mark here.
    checked_now = re.match(r"\s*(\S*/)?installed-check\s+([^|;&>]+)", cmd)
    if checked_now:
        sess_dir.mkdir(parents=True, exist_ok=True)
        for name in checked_now.group(2).split():
            (sess_dir / name.lower().replace("/", "_")).touch()
        return None

    # Judged per command: one venv install next to a global one must not exempt both.
    installs = [
        line for line in _effective_text(cmd).splitlines()
        if any(re.search(p, line) for p in INSTALL_PATTERNS)
        and not any(re.search(p, line) for p in EXEMPT_PATTERNS)
    ]
    if not installs:
        return None

    low = cmd.lower()
    checked = [p.name for p in sess_dir.iterdir()] if sess_dir.is_dir() else []
    hit = [n for n in checked if n in low]
    if not hit:
        return hookkit.GuardResult(deny=(
            "설치·내려받기 명령 전에 그 도구가 이미 있는지 확인해야 한다. "
            "이 명령에 들어 있는 도구 이름으로 installed-check <이름> 을 먼저 실행한다. "
            "다른 이름으로 돌린 확인은 인정하지 않는다."
        ), rule_id="install_unchecked")

    if "INSTALL_DESPITE_EXISTING=" in cmd:
        return None
    found = []
    for name in hit:
        result = RESULT_DIR / name
        if result.exists() and result.read_text(encoding="utf-8").startswith("found"):
            found.append(
                f"{name} : " + " / ".join(result.read_text(encoding="utf-8").splitlines()[1:6])
            )
    if not found:
        return None
    return hookkit.GuardResult(deny=(
        "installed-check 가 이미 설치돼 있다고 판정한 도구다. 새로 설치하지 말고 기존 설치본을 쓴다. "
        + " | ".join(found)
        + " | 기존 것을 알고도 다시 설치해야 하면 명령 앞에 "
        "INSTALL_DESPITE_EXISTING=<사유> 를 붙이고 사유를 보고에 쓴다."
    ), rule_id="already_installed")


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
