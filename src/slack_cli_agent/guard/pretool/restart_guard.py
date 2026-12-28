"""PreToolUse guard: a self-restart command from inside a turn denies.

A bot turn runs inside that turn's sandbox, and restarting the bot process
*from within the turn* deadlocks: the restart waits for the turn's in-flight
request to finish, and that request is the very one that triggered the
restart. The design rule is absolute: a turn never restarts itself; it only
writes an apply-request marker for a supervisor process (started by launchd,
outside any turn's sandbox) to act on later.

restart.py gives the engine the *marker* side of that rule. This guard is the
enforcement side: a Bash call that would stop, replace, or reload the running
bot is denied before it runs, with the message pointing at the marker path
instead.

What denies:
- ``launchctl`` with a mutating subcommand (kickstart / stop / bootout /
  bootstrap / unload / load / remove / kill / disable / enable) aimed at the
  bot's *own* services (RESTART_GUARD_SERVICES), or at a target the guard
  cannot resolve (a shell variable in the service name). Read-only
  ``launchctl list|print|blame|dumpstate`` is left alone -- a turn asking
  "is the worker up?" is fine; a turn kicking it is not.

  Registering or kicking a job that is not the running bot cannot deadlock
  the turn, so only the bot's own service labels are denied. With no service
  list configured every mutating call denies.
- a bot restart/apply script (``apply-restart.sh``, ``restart.sh``, or
  ``apply.sh``).
- ``kill``/``pkill``/``killall`` whose target names a configured bot
  process label or the bot's own pid (see RESTART_GUARD_LABELS).

There is deliberately no escape hatch: unlike install_guard's
INSTALL_DESPITE_EXISTING, the deadlock here is not a false positive the
operator can knowingly accept -- the only correct path is the marker, so
the guard always routes there.

Never fails the tool call -- every path here ends in exit 0.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "restart_guard"

#: launchctl subcommands that change what is running; read-only ones such as
#: list|print|blame|dumpstate are not matched and pass through.
_LAUNCHCTL_MUTATING = re.compile(
    r"\blaunchctl\s+(kickstart|stop|bootout|bootstrap|unload|load|remove"
    r"|kill|disable|enable)\b"
)

#: Only a command position counts, so a read such as ``test -e .../apply.sh``
#: or ``grep x apply.sh`` is not denied as a restart.
_RESTART_SCRIPT = re.compile(
    r"""(?:^|[;&|(`'"]|\$\()\s*"""
    r"""(?:\w+=\S*\s+)*"""
    r"""(?:(?:sudo|nohup|exec|time|env(?:\s+\w+=\S*)*|bash|sh|zsh|source|\.)(?:\s+-\S+)*\s+)*"""
    r"""(?:\S*/)?(?:apply-restart|restart|apply)\.sh\b""",
    re.MULTILINE,
)

#: ``> file`` / ``>> file`` / ``2> file`` targets; ``2>&1`` has no file target.
_REDIRECT_TARGET = re.compile(r"""\d*>>?[ \t]*(?:"[^"]*"|'[^']*'|[^\s;&|()<>'"]+)""")

#: Only deny when the target names a configured bot label or the bot's own
#: pid -- killing an unrelated subprocess is legitimate turn work.
_KILL_CMD = re.compile(r"\b(kill|pkill|killall)\b")

def _env_list(name: str) -> list[str]:
    """Comma/space-separated *name* read at call time, not at import.

    Reading at import makes the result depend on which module imported this
    one first, so an in-process caller gets the environment of an unrelated
    earlier caller.
    """
    return [x for x in re.split(r"[,\s]+", os.environ.get(name, "")) if x]


def _labels() -> list[str]:
    """Labels for the bot's own launchd jobs or pidfiles.

    Org-specific, so it comes from the environment rather than being hardcoded.
    """
    return _env_list("RESTART_GUARD_LABELS")


def _services() -> list[str]:
    """Services a mutating launchctl call must name to be allowed through.

    Empty means unknown, and then every mutating call denies.
    """
    return _env_list("RESTART_GUARD_SERVICES")


#: gui/<uid> domain spellings that are not an unresolved target.
_UID_FORMS = re.compile(r"\$\(\s*id\s+-u\s*\)|\$\{?UID\}?|\$\(\s*id\s+-u\s+-n\s*\)")


def _marker_path() -> str:
    """The marker the supervisor polls; writing it asks for a restart."""
    return os.environ.get("RESTART_GUARD_MARKER", "")


#: Marker body: epoch seconds, then this turn's "channel:ts" from TURN_ID, then
#: the change summary. The second line is how the worker knows not to wait on
#: or rerun this turn; the summary goes into the supervisor's completion DM.
_MARKER_BODY = "printf '%s\\n%s\\n%s\\n' \"$(date +%s)\" \"$TURN_ID\" \"<변경 요약>\""

_NOTE_HINT = (
    " <변경 요약> 1행은 무엇이 달라졌는지 제목이고, 이후 줄은 '- ' 불릿이다."
    " 점검(pytest), 재기동, 실패 시 되돌리기, 결과 DM 은 supervisor 가 한다."
)


def _marker_hint() -> str:
    marker = _marker_path()
    if marker:
        return (
            f" 재기동이 필요하면 {_MARKER_BODY} > {marker} 로"
            " apply-request 마커만 남기고 턴을 끝낸다." + _NOTE_HINT
        )
    return (
        f" 재기동이 필요하면 {_MARKER_BODY} 로 apply-request 마커만 남기고 턴을 끝낸다"
        " (supervisor 가 집는다)." + _NOTE_HINT
    )


def _names_service(segment: str, label: str) -> bool:
    """Whether *segment* targets *label* itself (not a longer sibling label).

    ``local.deagent.worker`` matches ``gui/501/local.deagent.worker`` and
    ``.../local.deagent.worker.plist`` but not ``local.deagent.worker2``.
    """
    pat = re.escape(label) + r"(?:\.plist)?(?![\w.-])"
    return re.search(pat, segment) is not None


_ASSIGN = re.compile(
    r"""(?:^|[;&\n])[ \t]*(?:export[ \t]+)?([A-Za-z_]\w*)=("[^"$`\\\n]*"|'[^'\n]*'|[^\s"'$`;&|()<>\\]+)"""
)


def _expand_constants(prefix: str, segment: str) -> str:
    """Replace ``$VAR``/``${VAR}`` in *segment* with literal assignments from *prefix*."""
    found = _ASSIGN.findall(prefix)
    for name, raw in found:
        if sum(1 for n, _ in found if n == name) > 1:
            continue
        value = raw[1:-1] if raw[:1] in "\"'" else raw
        pat = re.compile(r"\$\{" + name + r"\}|\$" + name + r"(?!\w)")
        segment = pat.sub(value.replace("\\", "\\\\"), segment)
    return segment


def _launchctl_targets_self(cmd: str) -> bool:
    """Whether a mutating launchctl call in *cmd* could hit the running bot."""
    services = _services()
    for m in _LAUNCHCTL_MUTATING.finditer(cmd):
        if not services:
            return True
        segment = re.split(r"&&|\|\||;|\||\n", cmd[m.end():], maxsplit=1)[0]
        segment = _expand_constants(cmd[:m.start()], segment)
        if any(_names_service(segment, lbl) for lbl in services):
            return True
        if "$" in _UID_FORMS.sub("", segment):
            return True
    return False


def _other_jobs_ok() -> str:
    """The note that launchd jobs other than the bot's own are fair game."""
    services = _services()
    if not services:
        return ""
    return (
        " 봇 자신의 서비스(" + ", ".join(services) + ")가 아닌 다른 launchd 작업은 "
        "등록, 기동, 해제를 턴 안에서 해도 된다. 소유자 승인이 필요한 것이 아니다: "
        "대상을 변수 없이 라벨이나 plist 경로로 리터럴하게 직접 적으면 통과한다."
    )


def _self_restart_reason(cmd: str) -> tuple[str, str] | None:
    """(rule id, deny reason) if *cmd* would restart the running bot, else None."""
    if _launchctl_targets_self(cmd):
        return "self_launchctl", (
            "봇 턴 안에서 launchctl 로 봇 프로세스를 멈추거나 되살리면 교착된다: 재기동은 "
            "지금 처리 중인 바로 그 요청이 끝나길 기다리는데, 그 요청이 이 턴이다."
            + _marker_hint() + _other_jobs_ok()
        )
    # Writing the script (redirect target, heredoc body) does not run it.
    runnable = _REDIRECT_TARGET.sub(" ", hookkit.strip_heredocs(cmd))
    if _RESTART_SCRIPT.search(runnable):
        return "self_restart_script", (
            "봇 턴 안에서 재기동·적용 스크립트를 직접 돌리면 교착된다 "
            "(reliability/restart.py 참고)." + _marker_hint()
        )
    labels = _labels()
    if _KILL_CMD.search(cmd) and labels:
        low = cmd.lower()
        hit = [lbl for lbl in labels if lbl.lower() in low]
        if hit:
            return "self_kill", (
                "이 kill 명령은 봇 자신(" + ", ".join(hit) + ")을 겨냥한다. 턴 안에서 "
                "봇을 죽이면 재기동이 교착된다." + _marker_hint()
            )
    return None


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name != "Bash":
        return None
    hit = _self_restart_reason(str(call.tool_input.get("command") or ""))
    return hookkit.GuardResult(deny=hit[1], rule_id=hit[0]) if hit else None


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
