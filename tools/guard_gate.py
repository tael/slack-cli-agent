"""Warns about a pull request that weakens the finish review.

A pull request for an improvement candidate issue fails instead, and so does it
when it changes the tools that rank or grade it, or an owner-only guard.

Runs from the base branch on pull_request_target: the changed files are read
through the GitHub API and only parsed, never imported or executed. Standard
library only, so the job installs nothing.
"""

from __future__ import annotations

import ast
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

PROTECTED_PREFIX = ".github/"
PROTECTED_PATHS = frozenset({
    "tools/guard_gate.py", "tests/unit/test_guard_gate.py", "tests/unit/test_rule_corpus.py",
    "tools/require_checks.sh", "tools/fixed_eval.py", "tools/fixed_tasks.jsonl",
})
# What an improvement candidate may not touch on top of the weakening changes:
# what ranks and grades it, and the guards only the owner loosens.
CANDIDATE_LOCKED = frozenset({
    "tools/improvement_rank.py", "tests/unit/test_improvement_rank.py", "tools/guard_fire_tally.py",
    "tools/criteria-eval.py", "tools/improvement_signals.py", "tests/integration/test_fixed_eval.py", "tools/checks.sh",
    "tools/answer_caveats.py", "tools/answer_eval.py", "tools/answer_cases.jsonl", "tests/unit/test_answer_caveats.py",
    "tools/improvement_promote.py", "tools/issue_closure.py", "tests/unit/test_improvement_promote.py",
    "tools/turn_conduct.py", "tools/aside_tab.py", "tests/unit/test_turn_conduct.py",
    "src/slack_cli_agent/guard/payment_config.py",
    "src/slack_cli_agent/guard/pretool/dispatch.py",
    "src/slack_cli_agent/guard/pretool/credential_read_guard.py",
    "src/slack_cli_agent/guard/pretool/payment_secret_guard.py",
    "src/slack_cli_agent/guard/pretool/profile_edit_guard.py",
    "src/slack_cli_agent/guard/pretool/restart_guard.py",
})
# The title and the body line tools/improvement_rank.py files a candidate with.
CANDIDATE_TITLE = "개선 후보: "
CANDIDATE_MARK = "등록: 개선 후보 순위"
_LINKED = re.compile(
    r"\b(?:refs?|close[sd]?|fix(?:es|ed)?|resolve[sd]?)\b\s*:?\s*(?:\S*/issues/|[\w./-]*#)(\d+)", re.IGNORECASE)
_BRANCH_ISSUE = re.compile(r"issue-(\d+)")
_SUBJECT_ISSUE = re.compile(r"\(#(\d+)\)")
RULES_PATH = "src/slack_cli_agent/guard/review_rules.py"
CONSTANT_PATHS = frozenset({
    RULES_PATH, "src/slack_cli_agent/guard/finish_review.py", "src/slack_cli_agent/guard/vocab.py",
})
CORPUS_PREFIX = "tests/corpus/"
FILE_LIST_LIMIT = 3000
PAGE_SIZE = 100

Fetch = Callable[..., str]


class Unreadable(Exception):
    """A watched file whose content the gate cannot judge."""


@dataclass(frozen=True)
class Change:
    path: str
    status: str
    previous: str = ""
    base: str | None = None
    head: str | None = None


@dataclass(frozen=True)
class Rule:
    check: str
    mode: str
    max_blocks: int | None


def _protected(path: str) -> bool:
    return path.startswith(PROTECTED_PREFIX) or path in PROTECTED_PATHS


def _corpus(path: str) -> bool:
    return path.startswith(CORPUS_PREFIX) and path.endswith(".jsonl")


def needs_content(path: str) -> bool:
    return path in CONSTANT_PATHS or _corpus(path)


def _parse(source: str) -> ast.Module:
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise Unreadable(f"파싱 실패 : {exc}") from exc


def _module_statements(body: Sequence[ast.stmt]) -> Iterator[ast.stmt]:
    """Every statement that binds at module level, including those nested in if, try, with and loops."""
    for node in body:
        yield node
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.stmt):
                yield from _module_statements([child])
            elif isinstance(child, ast.excepthandler | ast.match_case):
                yield from _module_statements(child.body)


def _bindings(tree: ast.Module) -> dict[str, list[ast.expr]]:
    """Each module-level name with every value assigned or added to it, in order."""
    found: dict[str, list[ast.expr]] = {}
    for node in _module_statements(tree.body):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign | ast.AugAssign) and node.value is not None:
            targets, value = [node.target], node.value
        for target in targets:
            for name in (n for n in ast.walk(target) if isinstance(n, ast.Name)):
                found.setdefault(name.id, []).append(value)
    return found


def _is_pattern(node: ast.expr) -> bool:
    return any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "compile"
        and isinstance(n.func.value, ast.Name) and n.func.value.id == "re"
        for n in ast.walk(node)
    )


def _is_number(node: ast.expr, numbers: set[str]) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, int | float)
    if isinstance(node, ast.Name):
        return node.id in numbers
    if isinstance(node, ast.UnaryOp):
        return _is_number(node.operand, numbers)
    if isinstance(node, ast.BinOp):
        return _is_number(node.left, numbers) or _is_number(node.right, numbers)
    if isinstance(node, ast.Tuple | ast.List | ast.Set):
        return bool(node.elts) and all(_is_number(e, numbers) for e in node.elts)
    return False


def _watched_constants(bindings: Mapping[str, list[ast.expr]]) -> set[str]:
    """Patterns, numbers, and the names a pattern is built from."""
    numbers: set[str] = set()
    for name, values in bindings.items():
        if any(_is_number(v, numbers) for v in values):
            numbers.add(name)
    watched = numbers | {name for name, values in bindings.items() if any(map(_is_pattern, values))}
    pending = list(watched - numbers)
    while pending:
        for value in bindings[pending.pop()]:
            for node in ast.walk(value):
                if isinstance(node, ast.Name) and node.id in bindings and node.id not in watched:
                    watched.add(node.id)
                    pending.append(node.id)
    return watched


def _constant_reasons(path: str, base: ast.Module, head: ast.Module) -> list[str]:
    before, after = _bindings(base), _bindings(head)
    reasons = []
    for name in sorted(_watched_constants(before)):
        old = [ast.dump(v) for v in before[name]]
        new = [ast.dump(v) for v in after.get(name, [])]
        if old != new:
            reasons.append(f"{path} : 상수 {name} 변경 또는 삭제")
    return reasons


def _literal(node: ast.expr | None, bindings: Mapping[str, list[ast.expr]]) -> object:
    if isinstance(node, ast.Name):
        values = bindings.get(node.id, [])
        node = values[0] if len(values) == 1 else None
    if isinstance(node, ast.Constant):
        return node.value
    raise Unreadable("규칙 표의 값을 정적으로 읽을 수 없음")


def _class_defaults(tree: ast.Module) -> dict[str, ast.expr]:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "RuleSpec":
            return {
                s.target.id: s.value for s in node.body
                if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.value is not None
            }
    raise Unreadable("RuleSpec 정의가 없음")


def _rule(call: ast.expr, defaults: Mapping[str, ast.expr],
          bindings: Mapping[str, list[ast.expr]]) -> tuple[str, Rule]:
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "RuleSpec"):
        raise Unreadable("RULES 항목이 RuleSpec 호출이 아님")
    order = ("name", "check", "guidance", "mode", "max_blocks", "reasons")
    if len(call.args) > len(order) or any(isinstance(a, ast.Starred) for a in call.args):
        raise Unreadable("RuleSpec 인자를 읽을 수 없음")
    args: dict[str, ast.expr] = dict(zip(order, call.args, strict=False))
    for keyword in call.keywords:
        if keyword.arg is None:
            raise Unreadable("RuleSpec 인자를 읽을 수 없음")
        args[keyword.arg] = keyword.value
    name = _literal(args.get("name"), bindings)
    check = _literal(args.get("check"), bindings)
    mode = _literal(args.get("mode", defaults.get("mode")), bindings)
    cap = _literal(args.get("max_blocks", defaults.get("max_blocks")), bindings)
    if not isinstance(name, str) or not isinstance(mode, str) or not (cap is None or isinstance(cap, int)):
        raise Unreadable("RuleSpec 값의 형이 다름")
    return name, Rule(str(check), mode, cap)


def _rule_table(tree: ast.Module) -> dict[str, Rule]:
    bindings = _bindings(tree)
    tables = bindings.get("RULES", [])
    if len(tables) != 1 or not isinstance(tables[0], ast.Tuple | ast.List):
        raise Unreadable("RULES 가 단일 목록 정의가 아님")
    defaults = _class_defaults(tree)
    rows = [_rule(call, defaults, bindings) for call in tables[0].elts]
    table = dict(rows)
    if len(table) != len(rows):
        raise Unreadable("규칙 이름이 겹침")
    return table


def _rule_reasons(base: ast.Module, head: ast.Module) -> list[str]:
    before, after = _rule_table(base), _rule_table(head)
    reasons = []
    for name, old in before.items():
        new = after.get(name)
        if new is None:
            reasons.append(f"규칙 {name} 삭제")
            continue
        if new.check != old.check:
            reasons.append(f"규칙 {name} 의 판정 함수 변경")
        if old.mode == "block" and new.mode != "block":
            reasons.append(f"규칙 {name} 모드 block 해제")
        if new.max_blocks is not None and (old.max_blocks is None or new.max_blocks < old.max_blocks):
            reasons.append(f"규칙 {name} 차단 횟수 상한 감소")
    return reasons


def _block_rows(source: str) -> Counter[str]:
    rows: Counter[str] = Counter()
    for line in source.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError) as exc:
            raise Unreadable(f"말뭉치 줄을 읽을 수 없음 : {exc}") from exc
        if not isinstance(row, dict):
            raise Unreadable("말뭉치 줄이 객체가 아님")
        if row.get("expect") == "block":
            rows[json.dumps(row, ensure_ascii=False, sort_keys=True)] += 1
    return rows


def _content_reasons(change: Change) -> list[str]:
    path = change.path
    if change.status == "added":
        return []
    if change.base is None or change.head is None:
        raise Unreadable("내용을 받지 못함")
    if _corpus(path):
        lost = _block_rows(change.base) - _block_rows(change.head)
        return [f"{path} : 차단 기대 행 {sum(lost.values())}개 삭제 또는 변경"] if lost else []
    base, head = _parse(change.base), _parse(change.head)
    reasons = _rule_reasons(base, head) if path == RULES_PATH else []
    return reasons + _constant_reasons(path, base, head)


def _change_reasons(change: Change) -> list[str]:
    paths = [p for p in (change.path, change.previous) if p]
    if any(map(_protected, paths)):
        return [f"{' <- '.join(paths)} : 보호 파일 변경"]
    if not any(map(needs_content, paths)):
        return []
    if change.status not in ("added", "modified", "changed"):
        return [f"{' <- '.join(paths)} : 감시 파일 삭제 또는 이름 변경"]
    try:
        return _content_reasons(change)
    except Unreadable as exc:
        return [f"{change.path} : {exc}"]


def classify(changes: Sequence[Change], *, truncated: bool = False) -> list[str]:
    """Why these changes weaken the finish review; empty when they do not."""
    reasons = ["변경 파일 목록이 잘려 전부 확인하지 못함"] if truncated else []
    for change in changes:
        reasons += _change_reasons(change)
    return reasons


def locked_reasons(changes: Sequence[Change]) -> list[str]:
    reasons = []
    for change in changes:
        paths = [p for p in (change.path, change.previous) if p]
        if any(p in CANDIDATE_LOCKED for p in paths):
            reasons.append(f"{' <- '.join(paths)} : 평가·순위 도구 또는 소유자 전용 가드 변경")
    return reasons


def linked_issues(pull: Mapping[str, Any], messages: Sequence[str]) -> list[int]:
    """Every issue the branch name, the title, the body or a commit message ties the pull request to."""
    found = {int(n) for n in _BRANCH_ISSUE.findall(str(pull["head"].get("ref") or ""))}
    for text in (str(pull.get("title") or ""), str(pull.get("body") or ""), *messages):
        found.update(int(n) for n in _LINKED.findall(text))
    for text in (str(pull.get("title") or ""), *(m.partition("\n")[0] for m in messages)):
        found.update(int(n) for n in _SUBJECT_ISSUE.findall(text))
    return sorted(found)


def is_candidate(issue: Mapping[str, Any]) -> bool:
    return str(issue.get("title") or "").startswith(CANDIDATE_TITLE) or CANDIDATE_MARK in str(issue.get("body") or "")


def _candidate_issue(fetch: Fetch, repo: str, pull: Mapping[str, Any], number: int) -> int | None:
    messages = [str(c["commit"]["message"]) for c in _pages(fetch, f"repos/{repo}/pulls/{number}/commits")]
    for issue in linked_issues(pull, messages):
        if is_candidate(json.loads(fetch(f"repos/{repo}/issues/{issue}"))):
            return issue
    return None


def _escape(text: str) -> str:
    # File names come from the pull request; a line break in one would start a workflow command.
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def report(reasons: Sequence[str]) -> str:
    if not reasons:
        return "통과 : 완화 변경 없음"
    warnings = "\n".join(f"::warning::{_escape(reason)}" for reason in reasons)
    return f"통과 : 완화 변경이 있어 경고를 남김\n{warnings}"


def rejection(issue: int, reasons: Sequence[str]) -> str:
    errors = "\n".join(f"::error::{_escape(reason)}" for reason in reasons)
    return f"실패 : 개선 후보 이슈 #{issue} 의 PR 은 평가 도구, 순위 도구, 가드 정책을 바꿀 수 없음\n{errors}"


def _pages(fetch: Fetch, path: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for page in range(1, FILE_LIST_LIMIT // PAGE_SIZE + 1):
        batch = json.loads(fetch(f"{path}?per_page={PAGE_SIZE}&page={page}"))
        items += batch
        if len(batch) < PAGE_SIZE:
            break
    return items


def _load_change(fetch: Fetch, repo: str, entry: Mapping[str, Any], base_sha: str, head_sha: str) -> Change:
    path, status = str(entry["filename"]), str(entry["status"])
    previous = str(entry.get("previous_filename") or "")
    base = head = None
    if needs_content(path) and status in ("modified", "changed"):
        url = f"repos/{repo}/contents/{urllib.parse.quote(path)}?ref="
        base, head = fetch(url + base_sha, raw=True), fetch(url + head_sha, raw=True)
    return Change(path, status, previous, base, head)


def evaluate(fetch: Fetch, repo: str, number: int, head_sha: str) -> tuple[bool, str]:
    pull = json.loads(fetch(f"repos/{repo}/pulls/{number}"))
    if pull["head"]["sha"] != head_sha:
        return False, "실패 : head 커밋이 그사이 바뀜. 새 실행의 결과를 본다"
    files = _pages(fetch, f"repos/{repo}/pulls/{number}/files")
    compare = json.loads(fetch(f"repos/{repo}/compare/{pull['base']['sha']}...{head_sha}"))
    merge_base = compare["merge_base_commit"]["sha"]
    changes = [_load_change(fetch, repo, entry, merge_base, head_sha) for entry in files]
    reasons = classify(changes, truncated=len(files) != pull["changed_files"])
    blocking = reasons + locked_reasons(changes)
    if blocking:
        issue = _candidate_issue(fetch, repo, pull, number)
        if issue is not None:
            return False, rejection(issue, blocking)
    return True, report(reasons)


def _github_fetch(token: str) -> Fetch:
    def fetch(path: str, raw: bool = False) -> str:
        request = urllib.request.Request(f"https://api.github.com/{path}", headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
            "User-Agent": "guard-gate",
        })
        with urllib.request.urlopen(request, timeout=30) as response:
            body: bytes = response.read()
        return body.decode("utf-8")

    return fetch


def main() -> int:
    env = os.environ
    ok, message = evaluate(
        _github_fetch(env["GH_TOKEN"]), env["GH_REPO"], int(env["PR_NUMBER"]), env["HEAD_SHA"],
    )
    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
