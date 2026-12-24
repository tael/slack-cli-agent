"""Document check: links, reachability and line-number citations.

A relative link to a missing file always fails. A document that no chain of
references from the entry documents reaches, and `file.py:123` citations, are
ratcheted: what existed before the rule is listed in the baseline file and may
only shrink. --update only lowers entries; adding or raising one is a hand edit
that shows up in review.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parent.parent

BASELINE = REPO_ROOT / "tools" / "docs_baseline.json"

ENTRY_DOCS = ("README.md", "AGENTS.md")

DOC_GLOBS = ("*.md", "docs/**/*.md", "tests/AGENTS.md")

_CODE = re.compile(r"^(?P<fence>```+|~~~+).*?^(?P=fence)|`[^`\n]*`", re.MULTILINE | re.DOTALL)
_LINK = re.compile(r"\]\(\s*<?([^)\s>]+)>?[^)]*\)")
_SCHEME = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*:")
# The upstream bot.py is a frozen read-only original, so its line numbers stay valid.
_LINE_CITATION = re.compile(r"(?<![\w-])(?!bot\.py)[\w-]+\.(?:py|sh|yml|toml):\d+")


@dataclass(frozen=True)
class Findings:
    broken_links: list[str] = field(default_factory=list)
    unreachable: list[str] = field(default_factory=list)
    line_citations: dict[str, int] = field(default_factory=dict)


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def read_docs(root: Path) -> dict[str, str]:
    """Document text keyed by path relative to `root`."""
    paths = {path for pattern in DOC_GLOBS for path in root.glob(pattern)}
    return {_nfc(path.relative_to(root).as_posix()): _nfc(path.read_text(encoding="utf-8")) for path in sorted(paths)}


def link_targets(text: str) -> list[str]:
    """Relative link targets outside code, without their anchors."""
    targets = [unquote(raw.partition("#")[0]) for raw in _LINK.findall(_CODE.sub("", text)) if not _SCHEME.match(raw)]
    return [target for target in targets if target]


def broken_links(docs: Mapping[str, str], root: Path) -> list[str]:
    broken = []
    for doc, text in docs.items():
        for target in link_targets(text):
            base = root if target.startswith("/") else (root / doc).parent
            if not (base / target.lstrip("/")).exists():
                broken.append(f"{doc}: {target}")
    return broken


def unreachable(docs: Mapping[str, str]) -> list[str]:
    """Documents that no chain of file-name references from the entry documents reaches."""
    names = {doc: re.compile(rf"(?<![\w-]){re.escape(Path(doc).name)}") for doc in docs}
    seen = {doc for doc in ENTRY_DOCS if doc in docs}
    todo = list(seen)
    while todo:
        text = docs[todo.pop()]
        found = [doc for doc, name in names.items() if doc not in seen and name.search(text)]
        seen.update(found)
        todo.extend(found)
    return sorted(set(docs) - seen)


def line_citations(docs: Mapping[str, str]) -> dict[str, int]:
    counts = {doc: len(_LINE_CITATION.findall(text)) for doc, text in docs.items()}
    return {doc: count for doc, count in counts.items() if count}


def measure(root: Path) -> Findings:
    docs = read_docs(root)
    return Findings(broken_links(docs, root), unreachable(docs), line_citations(docs))


def compare(now: Findings, baseline: Findings) -> list[str]:
    problems = [f"[link] {item}: 가리키는 파일이 없다" for item in now.broken_links]
    problems += [
        f"[unreachable] {doc}: README.md·AGENTS.md 에서 이어지는 문서에 링크를 넣는다 (DOCS.md)"
        for doc in now.unreachable
        if doc not in baseline.unreachable
    ]
    problems += [
        f"[unreachable] {doc}: 기준선에 있으나 위반이 아니다. --update 로 뺀다"
        for doc in baseline.unreachable
        if doc not in now.unreachable
    ]
    for doc in sorted(now.line_citations.keys() | baseline.line_citations.keys()):
        count, limit = now.line_citations.get(doc, 0), baseline.line_citations.get(doc, 0)
        if count > limit:
            problems.append(
                f"[line-citation] {doc}: 기준선 {limit} 건에서 {count} 건으로 늘었다. 함수·클래스 이름으로 쓴다"
            )
        elif count < limit:
            problems.append(f"[line-citation] {doc}: 기준선 {limit} 건이 실제 {count} 건보다 높다. --update 로 낮춘다")
    return problems


def tightened(now: Findings, baseline: Findings) -> Findings:
    """Baseline lowered to the measured values; entries are never added or raised."""
    return Findings(
        unreachable=[doc for doc in baseline.unreachable if doc in now.unreachable],
        line_citations={
            doc: min(limit, now.line_citations[doc])
            for doc, limit in baseline.line_citations.items()
            if doc in now.line_citations
        },
    )


def load(path: Path) -> Findings:
    if not path.exists():
        return Findings()
    body = json.loads(path.read_text(encoding="utf-8"))
    return Findings(unreachable=body["unreachable"], line_citations=body["line_citations"])


def save(path: Path, baseline: Findings) -> None:
    body = {
        "unreachable": sorted(baseline.unreachable),
        "line_citations": dict(sorted(baseline.line_citations.items())),
    }
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update", action="store_true", help="기준선을 실측값으로 낮춘다. 추가·상향은 하지 않는다")
    args = parser.parse_args(argv)
    now = measure(REPO_ROOT)
    if args.update:
        save(BASELINE, tightened(now, load(BASELINE)))
    problems = compare(now, load(BASELINE))
    for line in problems:
        print(line)
    print(f"위반 {len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
