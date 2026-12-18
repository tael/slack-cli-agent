"""Keep private strings out of the public repository.

Two sources of rules. GENERIC_RULES are shapes that are safe to publish: token
formats, home directories, e-mail addresses and Slack IDs. The private list, which
names real people, channels and hosts, lives outside the repository in the file
that `git config hooks.blockedLiteralsFile` points at (or SCA_BLOCKED_LITERALS_FILE);
its content must never be copied into the repository, tests or pull requests.

  --staged   added lines of the staged diff, generic rules plus the private list
  (default)  tracked files against the baseline, generic rules only, so CI needs
             no private file. Existing hits are pinned per file and rule and may
             only go down; --update lowers the baseline, never raises it.

Reports give path, line and rule name, never the matched text.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

BASELINE = REPO_ROOT / "tools" / "blocked_literals_baseline.json"

ENV_LIST = "SCA_BLOCKED_LITERALS_FILE"
CONFIG_KEY = "hooks.blockedLiteralsFile"

# Exit code for a list that is configured but cannot be read: silently skipping it
# would turn the check off on exactly the machine that set it up.
LIST_UNREADABLE = 2

HOME_ALLOWED = frozenset({"Shared", "runner", "user", "username", "you", "name", "example", "x"})
EMAIL_ALLOWED_DOMAIN = re.compile(r"^(example\.|localhost|.*\.invalid$|users\.noreply\.github\.com$)", re.IGNORECASE)
EMAIL_SHAPE = r"[A-Za-z0-9._%+-]+@(?P<domain>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})"
SLACK_ID_PLACEHOLDERS = ("EXAMPLE", "0123456789")


@dataclass(frozen=True)
class Rule:
    label: str
    pattern: re.Pattern[str]
    allowed: Callable[[re.Match[str]], bool] = lambda match: False


def _home_allowed(match: re.Match[str]) -> bool:
    return match.group("name") in HOME_ALLOWED


def _email_allowed(match: re.Match[str]) -> bool:
    return bool(EMAIL_ALLOWED_DOMAIN.match(match.group("domain")))


def _slack_id_allowed(match: re.Match[str]) -> bool:
    text = match.group(0)
    return not any(ch.isdigit() for ch in text) or any(mark in text for mark in SLACK_ID_PLACEHOLDERS)


GENERIC_RULES = (
    Rule(
        "token",
        re.compile(
            r"xox[abprs]-[0-9A-Za-z-]{10,}|xapp-\d-[0-9A-Za-z-]{10,}|sk-ant-[\w-]{20,}"
            r"|gh[pousr]_[A-Za-z0-9]{36,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
        ),
    ),
    Rule("home_path", re.compile(r"/(?:Users|home)/(?P<name>[A-Za-z0-9._-]+)/"), _home_allowed),
    Rule("email", re.compile(EMAIL_SHAPE), _email_allowed),
    Rule("slack_id", re.compile(r"\b[UCTWB][A-Z0-9]{8,10}\b"), _slack_id_allowed),
)


def load_local_rules(path: Path) -> list[Rule]:
    """Rules from the private list. Labels are positions, so a report never carries the value."""
    rules: list[Rule] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        source = entry[3:] if entry.startswith("re:") else re.escape(entry)
        label = f"private_list_{len(rules) + 1}"
        try:
            rules.append(Rule(label, re.compile(source, re.IGNORECASE)))
        except re.error as error:
            raise ValueError(f"{label} 의 정규식이 올바르지 않다 (위치 {error.pos})") from None
    return rules


def scan_line(line: str, rules: Iterable[Rule]) -> list[str]:
    """Labels of the rules the line breaks, one per rule."""
    labels = []
    for rule in rules:
        if any(not rule.allowed(match) for match in rule.pattern.finditer(line)):
            labels.append(rule.label)
    return labels


SKIP_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules"})


def tracked_files(root: Path) -> list[str]:
    """Tracked files; a tree without git, such as the push gate's export, is walked instead."""
    done = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=False)
    if done.returncode == 0:
        return [name.decode() for name in done.stdout.split(b"\0") if name]
    return sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and not SKIP_DIRS.intersection(path.relative_to(root).parts)
    )


def measure_tree(root: Path) -> dict[str, int]:
    """Hits of the generic rules per `path|rule`, over tracked text files."""
    counts: Counter[str] = Counter()
    for name in tracked_files(root):
        if (root / name).resolve() == BASELINE.resolve():
            continue
        try:
            text = (root / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line in text.splitlines():
            for label in scan_line(line, GENERIC_RULES):
                counts[f"{name}|{label}"] += 1
    return dict(counts)


def compare(measured: Mapping[str, int], baseline: Mapping[str, int]) -> list[str]:
    problems = []
    for key, count in measured.items():
        allowed = baseline.get(key)
        if allowed is None:
            problems.append(f"{key}: 비공개 문자열 후보 {count} 건이 기준선에 없다. 지우거나 자리표시자로 바꾼다")
        elif count > allowed:
            problems.append(f"{key}: 기준선 {allowed} 건에서 {count} 건으로 늘었다")
    for key, allowed in baseline.items():
        count = measured.get(key, 0)
        if count < allowed:
            problems.append(f"{key}: 기준선 {allowed} 건이 실제 {count} 건보다 높다. --update 로 낮춘다")
    return problems


def tightened(measured: Mapping[str, int], baseline: Mapping[str, int]) -> dict[str, int]:
    """Baseline lowered to the measured counts; entries are never added or raised."""
    return {key: min(allowed, measured[key]) for key, allowed in baseline.items() if key in measured}


def load(path: Path) -> dict[str, int]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save(path: Path, baseline: Mapping[str, int]) -> None:
    path.write_text(json.dumps(dict(sorted(baseline.items())), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def added_lines(diff: str) -> list[tuple[str, int, str]]:
    """(path, line number, text) for every added line of a zero-context diff."""
    found = []
    path = ""
    number = 0
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
        elif not in_hunk and line.startswith("+++ "):
            path = line[4:].split("\t")[0].removeprefix("b/")
        elif (hunk := HUNK.match(line)) is not None:
            number = int(hunk.group(1))
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            found.append((path, number, line[1:]))
            number += 1
    return found


def local_list_path(root: Path) -> Path | None:
    configured = os.environ.get(ENV_LIST)
    if not configured:
        command = ["git", "config", "--get", CONFIG_KEY]
        done = subprocess.run(command, cwd=root, capture_output=True, text=True, check=False)
        configured = done.stdout.strip()
    return Path(configured).expanduser() if configured else None


def check_staged(root: Path) -> int:
    rules: list[Rule] = list(GENERIC_RULES)
    listing = local_list_path(root)
    if listing is None:
        print(f"비공개 문자열 목록이 설정되지 않아 일반 패턴만 검사한다 (git config {CONFIG_KEY})", file=sys.stderr)
    else:
        try:
            rules.extend(load_local_rules(listing))
        except (OSError, UnicodeDecodeError, ValueError) as error:
            reason = error if isinstance(error, ValueError) else error.__class__.__name__
            print(f"비공개 문자열 목록을 읽지 못했다: {reason}", file=sys.stderr)
            return LIST_UNREADABLE
    diff = subprocess.run(
        [
            "git",
            "-c",
            "core.quotePath=false",
            "diff",
            "--cached",
            "--no-color",
            "--no-ext-diff",
            "-U0",
            "--diff-filter=d",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    ).stdout
    hits = [(path, number, label) for path, number, text in added_lines(diff) for label in scan_line(text, rules)]
    for path, number, label in hits:
        print(f"{path}:{number}: {label}")
    print(f"위반 {len(hits)}")
    return 1 if hits else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--staged", action="store_true", help="스테이지된 추가 줄을 일반 패턴과 비공개 목록으로 검사한다"
    )
    parser.add_argument("--update", action="store_true", help="기준선을 실측값으로 낮춘다. 추가·상향은 하지 않는다")
    args = parser.parse_args(argv)
    if args.staged:
        return check_staged(Path.cwd())
    measured = measure_tree(REPO_ROOT)
    baseline = load(BASELINE)
    if args.update:
        save(BASELINE, tightened(measured, baseline))
        baseline = load(BASELINE)
    problems = compare(measured, baseline)
    for line in problems:
        print(line)
    print(f"위반 {len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
