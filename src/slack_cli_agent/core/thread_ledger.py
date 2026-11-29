"""Per-thread turn ledger written by code at the end of each turn and rendered into new-session prompts."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))

QUESTION_LIMIT = 500
HEAD_LIMIT = 300
TAIL_LIMIT = 500
KEEP_FIRST = 3

MARKER = re.compile(r"\[\[[^\]\n]*\]\]")
STATS_PREFIXES = ("> 걸린 시간", "> 실행 모델", "> 주 실행모델", "> 토큰", "> 캐시", "> 사용한")
HEADER = (
    "[작업 장부 : 이 스레드의 지난 요청과 답 요지 {n}턴. "
    "아래쪽이 최근이고, 마지막 항목의 답이 지금 진행 중인 단계다]"
)


def _clean(text: str) -> str:
    lines: list[str] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith(STATS_PREFIXES):
            continue
        if MARKER.search(stripped):
            # A line that held only markers is dropped; mixed lines keep their text.
            stripped = MARKER.sub("", stripped).strip()
            if not stripped:
                continue
            raw = stripped
        lines.append(raw)
    return "\n".join(lines).strip()


def _head(answer: str) -> str:
    for line in answer.splitlines():
        if line.strip():
            return line.strip()[:HEAD_LIMIT]
    return ""


def _tail(answer: str) -> str:
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", answer) if p.strip()]
    return paragraphs[-1][:TAIL_LIMIT] if paragraphs else ""


def _flat(text: str) -> str:
    return " ".join(text.split())


def _kst(ts: str) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(ts), KST)
    except (ValueError, OverflowError, OSError):
        return None


class ThreadLedger:
    def __init__(self, root: Path, *, max_entries: int = 200) -> None:
        self._root = Path(root)
        self._max_entries = max(1, max_entries)

    def _path(self, channel: str, thread_ts: str) -> Path:
        return self._root / f"{channel}_{thread_ts}.jsonl"

    def _load(self, path: Path) -> list[dict[str, str]]:
        entries: list[dict[str, str]] = []
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict) or not isinstance(obj.get("ts"), str):
                    continue
                entries.append({k: str(obj.get(k) or "") for k in ("ts", "asker", "question", "head", "tail")})
        return entries

    def append(self, channel: str, thread_ts: str, *, ts: str, asker: str, question: str, answer: str) -> None:
        try:
            cleaned = _clean(answer)
            head = _head(cleaned)
            tail = _tail(cleaned)
            if tail == head:
                tail = ""
            entry = {
                "ts": ts,
                "asker": asker,
                "question": _clean(question)[:QUESTION_LIMIT],
                "head": head,
                "tail": tail,
            }
            self._root.mkdir(parents=True, exist_ok=True)
            path = self._path(channel, thread_ts)
            entries = self._load(path) if path.exists() else []
            for i, old in enumerate(entries):
                if old["ts"] == ts:
                    entries[i] = entry
                    break
            else:
                entries.append(entry)
            entries = entries[-self._max_entries :]
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries), encoding="utf-8")
            os.replace(tmp, path)
        except (OSError, ValueError) as exc:
            log.warning("작업 장부 기록 실패 : %s", exc)

    def render(self, channel: str, thread_ts: str, max_chars: int = 6000) -> str:
        try:
            path = self._path(channel, thread_ts)
            if not path.exists():
                return ""
            entries = self._load(path)
        except (OSError, ValueError) as exc:
            log.warning("작업 장부 읽기 실패 : %s", exc)
            return ""
        if not entries:
            return ""
        lines = self._lines(entries)
        header = HEADER.format(n=len(entries))
        text = "\n".join([header, *lines])
        if len(text) <= max_chars or len(entries) <= KEEP_FIRST + 1:
            return text
        # The first turns hold the goal and the latest hold the current step,
        # so the budget left after both goes to the newest middle turns.
        head = lines[:KEEP_FIRST]
        recent = [lines[-1]]
        budget = max_chars - len(header) - sum(len(x) + 1 for x in head) - len(lines[-1]) - 1
        budget -= len("[가운데 000턴 생략]") + 1
        for line in reversed(lines[KEEP_FIRST:-1]):
            if len(line) + 1 > budget:
                break
            budget -= len(line) + 1
            recent.insert(0, line)
        skipped = len(entries) - KEEP_FIRST - len(recent)
        if skipped <= 0:
            return text
        return "\n".join([header, *head, f"[가운데 {skipped}턴 생략]", *recent])

    @staticmethod
    def _lines(entries: list[dict[str, str]]) -> list[str]:
        out: list[str] = []
        prev_day = None
        for e in entries:
            when = _kst(e["ts"])
            if when is None:
                label = e["ts"]
            elif prev_day is not None and when.date() != prev_day:
                label = when.strftime("%m-%d %H:%M")
            else:
                label = when.strftime("%H:%M")
            if when is not None:
                prev_day = when.date()
            line = f"- {label} 요청 : {_flat(e['question'])} / 답 : {_flat(e['head'])}"
            if e["tail"]:
                line += f" / 끝 : {_flat(e['tail'])}"
            out.append(line)
        return out
