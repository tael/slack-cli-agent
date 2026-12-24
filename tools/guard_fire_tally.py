"""Per-guard fire tally over a time window, read from the bots' own logs.

Every guard that leaves a record is counted by decision. A guard with no
record anywhere is reported as unobservable, never as "never fired": a silent
log says nothing about a guard that cannot write to it. The pass-through
("allow") case is not recorded by any guard, so it is always unobservable.

--check-map is the lightweight check: every module under src/.../guard must be
listed here (as a guard with a log source, an unobservable guard, or a support
module), so a new guard cannot ship without saying how its fires are counted.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from slack_cli_agent.core.timezones import KST
from slack_cli_agent.guard.pretool.dispatch import ORDER

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_DIR = REPO_ROOT / "src" / "slack_cli_agent" / "guard"

DAY_SEC = 86400
DEFAULT_DAYS = 7

# Log sources: where a guard's fires are written.
PRETOOL = "pretool_log"
AUDIT = "audit"
STOP = "stop_log"
NUDGE = "nudge_log"
LITE = "lite_log"
SLOW = "slow_subagent_log"
NONE = "none"

SOURCE_FILES = {
    PRETOOL: "pretool-guards.jsonl",
    AUDIT: "audit.jsonl",
    STOP: "finish-hook-verify.jsonl",
    NUDGE: "parallel-nudge.jsonl",
    LITE: "lite-shadow.jsonl",
    SLOW: "slow-subagent.jsonl",
}
TIME_FIELDS = ("at", "time", "t")

STATUS_FIRED = "fired"
STATUS_IDLE = "never fired"
STATUS_BLIND = "unobservable"
STATUS_STRAY = "not registered"

# Decisions that are not a guard acting on a call.
NON_FIRE = frozenset({"error"})
SHOWN = ("deny", "rewrite", "context")


@dataclass(frozen=True)
class Entry:
    name: str
    source: str
    keys: tuple[str, ...] = ()
    note: str = ""


def _blind(name: str, note: str) -> Entry:
    return Entry(name, NONE, note=note)


#: Modules that are not a decision point: helpers, ledgers, hook entry points
#: that prepare state. They are listed so the map is exhaustive.
SUPPORT: tuple[str, ...] = (
    "__init__.py",
    "base.py",
    "finish_env_diff.py",
    "finish_modes.py",
    "finish_evidence.py",
    "pipeline.py",
    "hookkit.py",
    "repeat_deny.py",
    "vocab.py",
    "process_group.py",
    "claude_call.py",
    "command_writes.py",
    "delegation.py",
    "payment_config.py",
    "order_match.py",
    "pending_ledger.py",
    "plan_agent.py",
    "plan_prestart.py",
    "plan_start.py",
    "plan_short.py",
    "short_call.py",
    "skill_scan.py",
    "finish_checks.py",
    "review_rules.py",
    "lite_change.py",
    "main_direct.py",
    "steering.py",
    "query_route.py",
    "pretool/__init__.py",
    "pretool/dispatch.py",
    "pretool/engine_hook.py",
    "posttool/__init__.py",
)

#: Guards outside the PreToolUse dispatcher, by module path under guard/.
MODULES: dict[str, tuple[Entry, ...]] = {
    "mentions.py": (
        Entry("PlainMentionGuard", AUDIT, ("plain_mention",)),
        Entry("AddresseeGuard", AUDIT, ("wrong_addressee",)),
        _blind("BotMentionGuard", "output guard, applied without an audit row"),
        _blind("HumanMentionGuard", "output guard, applied without an audit row"),
    ),
    "lineref.py": (_blind("BareLineRefGuard", "output guard, applied without an audit row"),),
    "dropline.py": (_blind("ConfiguredLineDropGuard", "output guard, applied without an audit row"),),
    "rewrite.py": (Entry("RewriteLossGuard", AUDIT, ("rewrite_loss",)),),
    "watch.py": (
        Entry("WatchPromiseGuard", AUDIT, ("promise_without_watch", "promise_without_watch_retry_failed")),
    ),
    "figurative.py": (Entry("FigurativeGuard", AUDIT, ("figurative_fix",)),),
    "finish_hook.py": (Entry("finish_hook", STOP, note="Stop hook blocks, one sub-row per finding"),),
    "asked_check.py": (),
    "finish_review.py": (),
    "codex_finish_review.py": (_blind("codex_finish_review", "the rework is audited as a generic review row"),),
    "lite.py": (Entry("lite_shadow", LITE, note="one row per judged turn; a shadow log, not a decision"),),
    "posttool/parallel_nudge.py": (Entry("parallel_nudge", NUDGE),),
    "posttool/output_cap.py": (_blind("output_cap", "PostToolUse hook with no log"),),
    "posttool/plan_agent_result.py": (_blind("plan_agent_result", "PostToolUse hook with no log"),),
    "posttool/slow_subagent.py": (Entry("slow_subagent", SLOW, note="one row per subagent call over the limit"),),
    "posttool/steering.py": (_blind("steering", "PostToolUse hook with no log"),),
}


def _module_path(module: str) -> str:
    """``slack_cli_agent.guard.pretool.scan_guard`` as ``pretool/scan_guard.py``."""
    return module.removeprefix("slack_cli_agent.guard.").replace(".", "/") + ".py"


def pretool_entries() -> tuple[Entry, ...]:
    return tuple(Entry(name, PRETOOL) for name, _module, _bash in ORDER)


def all_entries() -> tuple[Entry, ...]:
    return pretool_entries() + tuple(e for entries in MODULES.values() for e in entries)


def map_problems(guard_dir: Path = GUARD_DIR) -> list[str]:
    """Modules missing from the map, and map rows whose module is gone."""
    on_disk = {p.relative_to(guard_dir).as_posix() for p in guard_dir.rglob("*.py") if "__pycache__" not in p.parts}
    dispatched = {_module_path(module): name for name, module, _bash in ORDER}
    mapped = set(SUPPORT) | set(MODULES) | set(dispatched)
    problems = [
        f"guard/{path}: not in tools/guard_fire_tally.py; add it as a guard with a log source, "
        "an unobservable guard, or a support module"
        for path in sorted(on_disk - mapped)
    ]
    problems += [
        f"tools/guard_fire_tally.py lists guard/{path}, which does not exist" for path in sorted(mapped - on_disk)
    ]
    return problems


def parse_time(value: object) -> float | None:
    """Epoch seconds from a number, an ISO string, or a naive local string (KST)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=KST)).timestamp()
    return None


def read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    """Dict rows of one log; blank, torn and non-object lines are skipped."""
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def discover_roots(home: Path) -> list[Path]:
    """Bot state roots under home: dot-directories holding one of the logs."""
    wanted = (SOURCE_FILES[AUDIT], SOURCE_FILES[PRETOOL])
    return sorted(p for p in home.glob(".*") if p.is_dir() and any((p / name).is_file() for name in wanted))


def source_files(roots: Iterable[Path], source: str) -> list[Path]:
    name = SOURCE_FILES[source]
    return [p for root in roots for p in (root / name, root / "state" / name) if p.is_file()]


def in_window(row: Mapping[str, Any], since: float, until: float) -> bool:
    for key in TIME_FIELDS:
        if key in row:
            stamp = parse_time(row[key])
            return stamp is not None and since <= stamp <= until
    return False


def attributions(source: str, row: Mapping[str, Any], by_key: Mapping[str, str]) -> list[tuple[str, str]]:
    """(row name, decision) pairs one log row counts for."""
    if source == PRETOOL:
        return [(str(row.get("guard")), str(row.get("decision")))]
    if source == AUDIT:
        owner = by_key.get(str(row.get("kind")))
        return [(owner, "fire")] if owner else []
    if source == NUDGE:
        return [("parallel_nudge", "fire")]
    if source == SLOW:
        return [("slow_subagent", "fire")]
    if source == LITE:
        return [("lite_shadow", "fire")]
    pairs: list[tuple[str, str]] = []
    if row.get("decision") == "block" and row.get("finding"):
        pairs += [("finish_hook", "deny"), (f"finish_hook/{row['finding']}", "deny")]
    logged = row.get("logged")
    if isinstance(logged, list):
        pairs += [("finish_hook", "context")]
        pairs += [(f"finish_hook/{item.get('name')}", "context") for item in logged if isinstance(item, dict)]
    return pairs


@dataclass
class Row:
    name: str
    source: str
    counts: Counter[str] = field(default_factory=Counter)
    status: str = STATUS_BLIND
    note: str = ""

    @property
    def fires(self) -> int:
        return sum(n for decision, n in self.counts.items() if decision not in NON_FIRE)


def tally(roots: Sequence[Path], since: float, until: float) -> list[Row]:
    entries = all_entries()
    by_key = {key: e.name for e in entries if e.source == AUDIT for key in e.keys}
    rows = {e.name: Row(e.name, e.source, note=e.note) for e in entries}
    present: dict[str, bool] = {}
    for source in SOURCE_FILES:
        files = source_files(roots, source)
        present[source] = bool(files)
        for path in files:
            for raw in read_jsonl(path):
                if not in_window(raw, since, until):
                    continue
                for name, decision in attributions(source, raw, by_key):
                    row = rows.setdefault(name, Row(name, source, status=STATUS_STRAY))
                    row.counts[decision] += 1
    for row in rows.values():
        if row.status == STATUS_STRAY:
            continue
        if row.source == NONE or not present.get(row.source, False):
            row.status = STATUS_BLIND
        else:
            row.status = STATUS_FIRED if row.fires else STATUS_IDLE
    return sorted(rows.values(), key=lambda r: (-r.fires, r.name))


def render(rows: Sequence[Row], days: float, roots: int) -> str:
    lines = [
        f"Guard fire tally, last {days:g} days, {roots} state roots",
        "",
        "| guard | source | deny | rewrite | context | other | error | fires | allow | status |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        shown = [row.counts[d] for d in SHOWN]
        other = sum(n for d, n in row.counts.items() if d not in (*SHOWN, *NON_FIRE))
        cells = [row.name, row.source, *shown, other, row.counts["error"], row.fires, "n/a", row.status]
        lines.append("| " + " | ".join(str(c) for c in cells) + " |")
    lines += ["", "allow is n/a for every guard: a call that passes is not recorded anywhere."]
    for status in (STATUS_IDLE, STATUS_BLIND, STATUS_STRAY):
        names = [r.name for r in rows if r.status == status]
        if names:
            lines.append(f"{status}: {', '.join(names)}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=float, default=DEFAULT_DAYS)
    parser.add_argument("--root", type=Path, action="append", help="bot state root; default: all under home")
    parser.add_argument("--check-map", action="store_true", help="fail when a guard module is not in the map")
    args = parser.parse_args(argv)
    if args.check_map:
        problems = map_problems()
        for line in problems:
            print(line)
        print(f"위반 {len(problems)}")
        return 1 if problems else 0
    roots = args.root or discover_roots(Path.home())
    now = time.time()
    print(render(tally(roots, now - args.days * DAY_SEC, now), args.days, len(roots)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
