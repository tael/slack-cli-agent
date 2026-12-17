#!/usr/bin/env python3
"""Turns one profile setting on, restarts the bot, runs one owner turn, and reverts on failure.

    ~/.<bot>/venv/bin/python tools/flag-canary.py <bot> <settings_key>=<json value> [--probe-body TEXT] [--dry-run]

Steps
1. Copy the profile to `<name>.json.bak-<timestamp>` beside it.
2. Set `settings.<key>` in the profile (atomic replace).
3. Restart the bot's services the way the supervisor does (`launchctl kickstart -k`
   on each service label) and wait until each service's PID file holds a new, live PID.
4. Run one owner turn through the real pipeline (tools/owner-turn-probe.py).
5. If the restart is not confirmed or the turn fails, write the backup back, restart
   again, print the reason and exit non-zero. On success print the audit row summary.

`--dry-run` prints the plan and changes nothing.

Exit codes: 0 canary passed, 1 canary failed and the profile was restored,
2 usage error or nothing to do, 3 canary failed and the restore itself failed.

Default probe sentence
The plan stage that starts the planner beside the engine (`plan_prestart`) applies to a
turn when all of these hold (`PlanStageMixin._plan_prestart_applies`):
- the option is on
- PLAN_GATE is in the turn env: the tier is a flow tier, the channel is not a chat
  channel, `plan_gate_responses` is above 0, and the turn can delegate
  (`Pipeline._plan_gate_env`)
- AGENT_DELEGATION is in the turn env: the owner's tool list has Agent and the engine
  has subagents (`Pipeline._delegation_env`)
- the main engine is claude
None of these reads the request text, and the owner tool list does not depend on it, so
the owner turn this tool runs takes that path whatever it says. The planner receives the
tail of the request and splits it into branches, so the default sentence is made of two
independent read-only lookups: it gives the planner something to split and delegate, and
it cannot edit files or leave a restart marker.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import stat
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from probe_profiles import NAME_PATTERN, profile_dirs, profile_path

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.reliability.restart import restart_confirmed
from slack_cli_agent.reliability.supervisor import read_pid
from slack_cli_agent.storage.atomic_file import write_text_atomic

DEFAULT_PROBE_BODY = (
    "서로 독립인 두 가지를 확인해서 한 줄로 합쳐 답해라. "
    "(1) 작업 디렉터리 최상위의 파일과 폴더 개수 (2) 지금 UTC 시각. "
    "읽기만 하고 아무것도 수정·설치·재기동하지 마라."
)
SERVICE_ROLES = ("worker", "ingress")
RESTART_WAIT_SEC = 120.0
EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_RESTORE_FAILED = 0, 1, 2, 3
SUMMARY_FIELDS = ("ok", "elapsed", "model", "effort", "turns", "session_id")


class StepResult(NamedTuple):
    ok: bool
    detail: str = ""


def parse_assignment(item: str) -> tuple[str, Any]:
    """`key=<json value>`; the value must be valid JSON (strings need quotes)."""
    key, sep, raw = item.partition("=")
    if not sep or not key:
        raise ValueError(f"key=<json value> 형식이어야 한다 : {item!r}")
    try:
        return key, json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"값이 JSON 이 아니다 : {raw!r} ({exc.msg})") from exc


def backup_path(profile_file: Path, stamp: str) -> Path:
    return profile_file.with_name(f"{profile_file.name}.bak-{stamp}")


def _indent_of(text: str) -> int:
    lines = text.splitlines()
    if len(lines) > 1 and lines[1].startswith(" "):
        return len(lines[1]) - len(lines[1].lstrip(" "))
    return 2


def with_setting(text: str, key: str, value: Any) -> str:
    """The profile JSON text with `settings.<key>` set, keeping the file's indent."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("프로필이 JSON 객체가 아니다")
    settings = data.get("settings")
    if settings is None:
        settings = {}
    if not isinstance(settings, dict):
        raise ValueError("프로필의 settings 가 객체가 아니다")
    data["settings"] = {**settings, key: value}
    return json.dumps(data, ensure_ascii=False, indent=_indent_of(text)) + "\n"


def write_profile(path: Path, text: str) -> None:
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    write_text_atomic(path, text, mode=mode, parents=False)


def run_canary(
    *,
    profile_file: Path,
    key: str,
    value: Any,
    restart: Callable[[], StepResult],
    probe: Callable[[], StepResult],
    stamp: str,
    out: Callable[[str], None] = print,
) -> int:
    """Applies the setting, checks it with a restart and one turn, restores on failure."""
    original = profile_file.read_text(encoding="utf-8")
    updated = with_setting(original, key, value)
    backup = backup_path(profile_file, stamp)
    write_profile(backup, original)
    out(f"백업 : {backup}")
    write_profile(profile_file, updated)
    out(f"설정 : settings.{key} = {json.dumps(value, ensure_ascii=False)}")

    failure = ""
    try:
        started = restart()
        if not started.ok:
            failure = f"재기동 확인 실패 : {started.detail}"
        else:
            out(f"재기동 확인 : {started.detail}")
            turn = probe()
            if not turn.ok:
                failure = f"오너 턴 실패 : {turn.detail}"
            else:
                out(f"오너 턴 통과 : {turn.detail}")
    except (Exception, SystemExit, KeyboardInterrupt) as exc:  # noqa: BLE001 - any failure must reach the restore
        failure = f"{type(exc).__name__} : {exc}"
    if not failure:
        return EXIT_OK

    out(f"canary 실패 : {failure}")
    try:
        write_profile(profile_file, original)
        out(f"프로필 원복 : {profile_file}")
        back = restart()
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - report the failed restore, do not hide the cause
        out(f"원복 실패 : {type(exc).__name__} : {exc}  (백업 {backup})")
        return EXIT_RESTORE_FAILED
    if not back.ok:
        out(f"원복 뒤 재기동 확인 실패 : {back.detail}  (백업 {backup})")
        return EXIT_RESTORE_FAILED
    out(f"원복 뒤 재기동 확인 : {back.detail}")
    return EXIT_FAILED


def restart_services(
    profile: Profile,
    *,
    kickstart: Callable[[str], bool],
    alive: Callable[[str], bool],
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
    wait_sec: float = RESTART_WAIT_SEC,
) -> StepResult:
    """Kickstarts every service and waits for each PID file to hold a new live PID."""
    pid_paths = {role: profile.paths.pid_file(role) for role in SERVICE_ROLES}
    before = {role: read_pid(path) for role, path in pid_paths.items()}
    for role in SERVICE_ROLES:
        if not kickstart(f"{profile.launch_label}.{role}"):
            return StepResult(False, f"{profile.launch_label}.{role} kickstart 실패")
    deadline = now() + wait_sec
    pending = set(SERVICE_ROLES)
    while pending and now() < deadline:
        pending = {
            role for role in pending
            if not restart_confirmed(pid_before=before[role], pid_after=read_pid(pid_paths[role]), alive=alive)
        }
        if pending:
            sleep(1.0)
    if pending:
        return StepResult(False, f"새 PID 를 못 봤다 : {', '.join(sorted(pending))} ({wait_sec:.0f}초)")
    after = {role: read_pid(path) for role, path in pid_paths.items()}
    return StepResult(True, ", ".join(f"{role} {before[role]} -> {after[role]}" for role in SERVICE_ROLES))


def audit_summary(audit_log: Path, message_ts: str) -> dict[str, Any]:
    """The request row of the probe turn in audit.jsonl, reduced to SUMMARY_FIELDS."""
    try:
        lines = audit_log.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for line in reversed(lines[-200:]):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("message_ts") == message_ts:
            return {k: row[k] for k in SUMMARY_FIELDS if k in row}
    return {}


def _load_owner_turn_probe() -> Any:
    path = Path(__file__).resolve().parent / "owner-turn-probe.py"
    spec = importlib.util.spec_from_file_location("owner_turn_probe", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def owner_turn(bot: str, body: str) -> StepResult:
    """One owner turn with the profile as it is on disk now (no in-process overrides)."""
    tool = _load_owner_turn_probe()
    profile = Profile.load(bot, profile_dirs())
    result = tool.run_owner_turn(profile, body)
    summary = audit_summary(profile.paths.audit_log, result.ts)
    detail = f"{json.dumps(summary, ensure_ascii=False)} outcome={result.outcome!r}"
    return StepResult(tool.exit_code_for(result.outcome) == 0, detail)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="프로필 settings 키 하나를 켜고 재기동·오너 1턴으로 확인한다. 실패하면 원복한다",
    )
    ap.add_argument("bot")
    ap.add_argument("assignment", help="<settings_key>=<json 값>")
    ap.add_argument("--probe-body", default=DEFAULT_PROBE_BODY)
    ap.add_argument("--dry-run", action="store_true", help="프로필 변경·재기동 없이 할 일만 출력한다")
    a = ap.parse_args(argv)
    if not NAME_PATTERN.match(a.bot):
        print(f"봇 이름이 아니다 : {a.bot!r}", file=sys.stderr)
        return EXIT_USAGE
    try:
        key, value = parse_assignment(a.assignment)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    path = profile_path(a.bot)
    if path is None:
        searched = ", ".join(str(d) for d in profile_dirs())
        print(f"프로필 {a.bot} 을 찾지 못했다. 검색 경로 : {searched}", file=sys.stderr)
        return EXIT_USAGE
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")  # noqa: DTZ005 - local time labels the backup file name
    if a.dry_run:
        print(f"[dry-run] 프로필 : {path}")
        print(f"[dry-run] 백업 : {backup_path(path, stamp)}")
        print(f"[dry-run] 설정 : settings.{key} = {json.dumps(value, ensure_ascii=False)}")
        try:
            label = Profile.load(a.bot, profile_dirs()).launch_label
        except ConfigError:
            label = "<launch_label>"
        print(f"[dry-run] 재기동 : {', '.join(f'{label}.{r}' for r in SERVICE_ROLES)}")
        print(f"[dry-run] 오너 턴 : {a.probe_body}")
        print("[dry-run] 실패하면 백업으로 원복하고 재기동한다")
        return EXIT_OK

    from slack_cli_agent.supervise_cli import _kickstart, _pid_alive

    def restart() -> StepResult:
        return restart_services(Profile.load(a.bot, profile_dirs()), kickstart=_kickstart, alive=_pid_alive)

    return run_canary(
        profile_file=path, key=key, value=value, restart=restart,
        probe=lambda: owner_turn(a.bot, a.probe_body), stamp=stamp,
    )


if __name__ == "__main__":
    sys.exit(main())
