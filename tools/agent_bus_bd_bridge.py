#!/usr/bin/env python3
"""Link requests addressed to claude-code-sca on the agent bus to bd issues.

    tools/agent_bus_bd_bridge.py [--dry-run] [--limit N] [--repo DIR] [--state FILE] [--channel ID]

Reads recent bus messages with `agent-bus read` (its text output is the only stable surface; `inbox`
advances a shared cursor and would starve other readers). For each message whose TO names the target:

- a message citing a bd id gets a comment on that issue;
- a message citing none gets a new issue labelled agent-bus;
- progress reports (own sender, or a body starting with "[sca") are skipped.

Handled message timestamps are kept in a state file, so a rerun never repeats an action. Nothing is
posted to Slack.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from slack_cli_agent.storage.atomic_file import write_text_atomic

TARGET = "claude-code-sca"
LABEL = "agent-bus"
AGENT_BUS = Path("~/.shinji/agent-share/bin/agent-bus").expanduser()
DEFAULT_REPO = Path("~/Jobs/slack-cli-agent").expanduser()
DEFAULT_STATE = Path("~/.local/state/sca/agent_bus_bd_bridge.json").expanduser()
TITLE_MAX = 100

_LINE = re.compile(r"^(\d+\.\d+) (\S+) -> ([^:]*): (.*)$")
_BD_ID = re.compile(r"\bsca-[a-z0-9]{3,}\b")
_TO_SPLIT = re.compile(r"[,\s]+")

Runner = Callable[[list[str]], str]


@dataclass(frozen=True)
class BusMessage:
    ts: str
    sender: str
    to: list[str]
    body: str


def parse_line(line: str) -> BusMessage | None:
    match = _LINE.match(line.strip())
    if not match:
        return None
    ts, sender, to, body = match.groups()
    return BusMessage(ts, sender, [t.lower() for t in _TO_SPLIT.split(to.strip()) if t], body)


def is_addressed(msg: BusMessage) -> bool:
    return TARGET in msg.to


def is_progress_report(msg: BusMessage) -> bool:
    return msg.sender.lower() == TARGET or msg.body.lstrip().lower().startswith("[sca")


def cited_ids(msg: BusMessage) -> list[str]:
    return list(dict.fromkeys(_BD_ID.findall(msg.body)))


def make_title(body: str) -> str:
    first = next((ln.strip() for ln in body.splitlines() if ln.strip()), body.strip())
    return first if len(first) <= TITLE_MAX else first[: TITLE_MAX - 1] + "…"


def source_note(msg: BusMessage, channel: str) -> str:
    where = f"ts {msg.ts}, 발신 {msg.sender}"
    if channel:
        where += f", https://slack.com/archives/{channel}/p{msg.ts.replace('.', '')}"
    return f"agent-bus 원문 ({where})"


def plan_actions(msgs: list[BusMessage], done: dict[str, str], channel: str) -> list[dict[str, str]]:
    """One action per unhandled, addressed, non-report message."""
    actions: list[dict[str, str]] = []
    for msg in msgs:
        if msg.ts in done or not is_addressed(msg) or is_progress_report(msg):
            continue
        note = source_note(msg, channel)
        ids = cited_ids(msg)
        if ids:
            actions.append({"ts": msg.ts, "kind": "comment", "bd": ids[0], "text": f"{msg.body}\n\n{note}"})
        else:
            actions.append({"ts": msg.ts, "kind": "create", "title": make_title(msg.body),
                            "text": f"{msg.body}\n\n{note}"})
    return actions


def execute(action: dict[str, str], bd: Runner) -> str:
    """Runs one action and returns the bd id it touched."""
    if action["kind"] == "comment":
        bd(["comments", "add", action["bd"], action["text"]])
        return action["bd"]
    out = bd(["create", action["title"], "-d", action["text"], "-l", LABEL, "-p", "1", "--silent"])
    found = _BD_ID.search(out)
    return found.group(0) if found else out.strip()


def load_state(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def run_bridge(bus_text: str, bd: Runner, state_path: Path, *, dry_run: bool, channel: str = "") -> list[str]:
    msgs = [m for m in map(parse_line, bus_text.splitlines()) if m]
    done = load_state(state_path)
    report: list[str] = []
    for action in plan_actions(msgs, done, channel):
        label = action.get("bd") or action["title"]
        if dry_run:
            report.append(f"[예행] {action['kind']} {action['ts']} {label}")
            continue
        try:
            done[action["ts"]] = execute(action, bd)
        except (OSError, subprocess.SubprocessError) as exc:
            report.append(f"[실패] {action['kind']} {action['ts']} {label}: {exc}")
            continue
        write_text_atomic(state_path, json.dumps(done, ensure_ascii=False))
        report.append(f"[완료] {action['kind']} {action['ts']} {done[action['ts']]}")
    return report


def subprocess_runner(cmd: list[str], cwd: Path | None = None) -> str:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=True, timeout=60).stdout


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE)
    ap.add_argument("--channel", default="", help="채널 ID, 지정하면 원문 링크를 적는다")
    args = ap.parse_args(argv)
    try:
        bus_text = subprocess_runner([str(AGENT_BUS), "read", "--limit", str(args.limit)])
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"버스 조회 실패: {exc}", file=sys.stderr)
        return 1

    def bd(cmd: list[str]) -> str:
        return subprocess_runner(["bd", *cmd], cwd=args.repo)

    lines = run_bridge(bus_text, bd, args.state, dry_run=args.dry_run, channel=args.channel)
    print("\n".join(lines) if lines else "새로 처리할 메시지 없음")
    return 1 if any(ln.startswith("[실패]") for ln in lines) else 0


if __name__ == "__main__":
    sys.exit(main())
