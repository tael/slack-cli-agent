"""Flags a pull request that weakens the finish review, until a bound review releases it.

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

#: GitHub user ids whose approval releases a weakening pull request. Read from the
#: base branch, so a pull request cannot add itself. Empty releases nothing.
REVIEWER_IDS: frozenset[int] = frozenset()

PROTECTED_PREFIX = ".github/"
PROTECTED_PATHS = frozenset({
    "tools/guard_gate.py", "tests/unit/test_guard_gate.py", "tests/unit/test_rule_corpus.py",
    "tools/require_checks.sh",
})
RULES_PATH = "src/slack_cli_agent/guard/review_rules.py"
CONSTANT_PATHS = frozenset({
    RULES_PATH, "src/slack_cli_agent/guard/finish_review.py", "src/slack_cli_agent/guard/vocab.py",
})
CORPUS_PREFIX = "tests/corpus/"
FILE_LIST_LIMIT = 3000
PAGE_SIZE = 100
ATTESTATION_RE = re.compile(r"^[ \t]*missed=0 sample=[1-9]\d*[ \t\r]*$", re.MULTILINE)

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


def verdict(reasons: Sequence[str], reviews: Sequence[Mapping[str, Any]], *, head_sha: str, author_id: int,
            reviewer_ids: frozenset[int]) -> tuple[bool, str]:
    """Whether the pull request passes. `reviews` are in the order GitHub lists them, oldest first."""
    if not reasons:
        return True, "통과 : 완화 변경 없음"
    listing = "\n".join(f"- {reason}" for reason in reasons)
    allowed = [
        review for review in reviews
        if review.get("state") != "PENDING"
        and (review.get("user") or {}).get("id") in reviewer_ids - {author_id}
    ]
    if allowed:
        last = allowed[-1]
        if (last.get("state") == "APPROVED" and last.get("commit_id") == head_sha
                and ATTESTATION_RE.search(str(last.get("body") or ""))):
            return True, f"통과 : 완화 변경을 검토자가 승인함\n{listing}"
    return False, (
        f"실패 : 완화 변경이 검토 없이 남아 있음\n{listing}\n"
        "해제 조건 : 지정 검토자의 마지막 리뷰가 현재 head 커밋에 대한 승인이고 본문에 'missed=0 sample=N' 줄이 있음"
    )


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
    reviews = _pages(fetch, f"repos/{repo}/pulls/{number}/reviews")
    return verdict(reasons, reviews, head_sha=head_sha, author_id=pull["user"]["id"], reviewer_ids=REVIEWER_IDS)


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
