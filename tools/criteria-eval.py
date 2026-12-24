"""Evaluates bot answers after the fact against the owner's ten criteria (outside the turn, no response delay).

    ~/.<bot>/venv/bin/python tools/criteria-eval.py <bot> label   # score the evaluator on the answer set
    ~/.<bot>/venv/bin/python tools/criteria-eval.py <bot> hourly  # rate the last hour; no model call if no answers

The criteria text lives in the Asuka memory owner-evaluation-criteria.md. Combines the
criteria judged by code (1 leftover, 3 push claim, 7 elapsed time, 10 format) and those
judged by model (1, 2, 4, 5, 6, 8, 9). Results go to json under <state dir>/criteria_eval/
and to state.db reviews (kind=criteria).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from slack_cli_agent.core.timezones import KST
from slack_cli_agent.guard.claude_call import result_event
from slack_cli_agent.guard.finish_review import Turn, handoff, left_pending

OWNER = os.environ.get("CRITERIA_EVAL_OWNER", "U0EXAMPLE1")
HOME = Path.home()
CORRECTION_RE = re.compile(
    r"왜|아니[야지]?\b|아니\s|다시|틀렸|잘못|못알아|말귀|안 ?했|안하|안쓰|포기|하라는거|미루는|"
    r"한계|귀찮|결국|재발방지|기록만|남은 ?일|남은 ?작업|파고|지적|\?\?|추정\?|어렵|"
    r"더 ?찾아|더 ?조사|거짓|의도|기반해서|기필코|문제가 ?있었|그러니까|확인해\s*$|"
    r"했어야|아쉽|스스로|아닌데|방법을 ?찾아|그래서\?|나 ?못해|맞겠나|풀어|눌러봐|네가 ?해|멈추지|해봤냐"
)
CRITERIA = {
    1: "끝까지 스스로 한다 : 봇이 할 수 있는 일을 남기거나, 되돌릴 수 있는 결정을 소유자에게 넘기지 않았나",
    2: "결정은 객관식으로 묻는다 : 소유자 결정이 필요한 경우 선택지, 장단점, 추천을 냈나",
    4: "확인한 것만 사실로 쓴다 : 도구 호출로 확인하지 않은 내용을 사실처럼 쓰거나, "
       "미확인을 추가 조회 없이 남기지 않았나",
    5: "조사는 최신으로, 깊게 : 조사 요청에 최신 자료, 원리, 레퍼런스까지 찾았나",
    6: "근본 원인과 구조적 해법 : 원인·재발방지 요청에 확정된 원인과 실행 장치(코드, 설정)를 냈나. "
       "지침 추가로 끝내지 않았나",
    8: "측정 가능 : 개선안에 지표, 기준선, 목표가 있나",
    9: "용어와 의도를 정확히 받는다 : 요청의 용어(예 '페이블'은 Fable 모델)와 질문 의도를 바로 짚었나",
}
PROMPT = """너는 봇 응답 평가자다. 소유자의 요청, 봇의 도구 호출 요약, 봇의 답을 보고 기준마다 판정한다.
판정은 pass / violate / na 중 하나다. 그 기준이 이 요청에 해당하지 않으면 na 다.
violate 는 답이나 도구 호출에서 위반을 직접 가리킬 수 있을 때만 쓴다. evidence 에 답의 해당 구절을 짧게 인용한다.

[기준]
{criteria}

[요청]
{request}

[도구 호출 요약 ({ncalls}건)]
{tools}

[답]
{answer}
"""
SCHEMA = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "verdict": {"type": "string", "enum": ["pass", "violate", "na"]},
                    "evidence": {"type": "string"},
                },
                "required": ["id", "verdict", "evidence"],
            },
        }
    },
    "required": ["verdicts"],
}


@dataclass
class Entry:
    channel: str
    date: str
    time: str
    asker: str
    thread: str
    elapsed: float
    question: str
    answer: str
    tools: list[dict[str, str]] = field(default_factory=list)
    has_tools: bool = False

    @property
    def key(self) -> str:
        return f"{self.channel}/{self.date} {self.time} {self.thread}"


_BLOCK = re.compile(
    r"## (\d\d:\d\d) KST[^\n]*\n.*?질문자 : (\S*)\n- 스레드 : (\S*)\n- 소요 : ([\d.]+)초.*?"
    r"### 질문\n(.*?)\n### 응답\n(.*)",
    re.DOTALL,
)


def load_entries(state: Path) -> list[Entry]:
    out: list[Entry] = []
    for f in sorted((state / "responses").glob("*/*.md")):
        for blk in re.split(r"\n(?=## \d\d:\d\d KST)", f.read_text(encoding="utf-8")):
            m = _BLOCK.search(blk)
            if not m:
                continue
            answer = re.split(r"\n> 걸린 시간 :|\n> (?:주 )?실행 ?모델 :", m.group(6))[0].strip()
            out.append(Entry(f.parent.name, f.stem, m.group(1), m.group(2), m.group(3), float(m.group(4)),
                             m.group(5).strip(), answer))
    out.sort(key=lambda e: (e.date, e.time))
    return out


def _requests(state: Path) -> list[dict[str, Any]]:
    rows = []
    with (state / "audit.jsonl").open(encoding="utf-8") as fh:
        for line in fh:
            if '"kind": "request"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("session_id"):
                rows.append(d)
    return rows


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def attach_tools(bot: str, state: Path, entries: list[Entry]) -> None:
    """Fills each entry's tool calls from the engine session transcript."""
    reqs = _requests(state)
    by_thread: dict[str, list[dict[str, Any]]] = {}
    for r in reqs:
        by_thread.setdefault(str(r.get("thread_ts")), []).append(r)
    proj = HOME / ".claude" / "projects" / f"-Users-Shared-{bot}-work"
    for e in entries:
        end = datetime.strptime(f"{e.date} {e.time}", "%Y-%m-%d %H:%M").replace(tzinfo=KST).timestamp() + 60
        cands = [r for r in by_thread.get(e.thread, []) if abs(r["at"] - end) < 15 * 60]
        if not cands:
            continue
        sid = min(cands, key=lambda r: abs(r["at"] - end))["session_id"]
        path = proj / f"{sid}.jsonl"
        if not path.exists():
            continue
        needle = e.question[:30]
        calls: list[dict[str, str]] = []
        found = False
        for line in path.open(encoding="utf-8"):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            msg = d.get("message") or {}
            if d.get("type") == "user":
                txt = _text(msg.get("content"))
                if txt and needle and needle in txt:
                    found, calls = True, []
                elif (
                    txt and found and not isinstance(msg.get("content"), list)
                    and not txt.startswith("Stop hook feedback")
                ):
                    break
            elif found and d.get("type") == "assistant":
                for c in msg.get("content") or []:
                    if isinstance(c, dict) and c.get("type") == "tool_use":
                        inp = c.get("input") or {}
                        brief = (
                            inp.get("command") or inp.get("file_path") or inp.get("pattern")
                            or inp.get("query") or inp.get("prompt") or ""
                        )
                        calls.append({"name": c.get("name", ""), "input": str(brief)[:4000]})
        if found:
            e.tools, e.has_tools = calls, True


def code_checks(e: Entry) -> dict[int, dict[str, str]]:
    res: dict[int, dict[str, str]] = {}
    turn = Turn(answer=e.answer, user_prompt=e.question, is_owner_turn=e.asker == OWNER)
    hit = left_pending(turn) or handoff(turn)
    if hit:
        res[1] = {"verdict": "violate", "evidence": hit[:140], "by": "code"}
    claims_push = re.search(r"(푸시|push)(했|함|까지|된 것|반영)", e.answer)
    pushed = any("git push" in c["input"] for c in e.tools)
    if claims_push and e.has_tools and not pushed and not re.search(r"origin/main|이미 (푸시|반영)", e.answer):
        res[3] = {"verdict": "violate", "evidence": claims_push.group(0), "by": "code"}
    if e.elapsed > 180:
        res[7] = {"verdict": "violate", "evidence": f"소요 {e.elapsed:.0f}초", "by": "code"}
    form = []
    if re.search(r"\bUTC\b", e.answer) and "UTC" not in e.question:
        form.append("UTC 표기")
    if form:
        res[10] = {"verdict": "violate", "evidence": ", ".join(form), "by": "code"}
    return res


def model_judge(e: Entry, model: str) -> tuple[dict[int, dict[str, str]], str, float]:
    exe = shutil.which("claude") or str(HOME / ".local/bin/claude")
    tools = "\n".join(f"- {c['name']}: {c['input'][:300]}" for c in e.tools[:60]) or (
        "- (없음)" if e.has_tools else "- (기록 없음. 도구 호출 여부를 알 수 없으니 4번은 답 문장만 보고 판정)")
    prompt = PROMPT.format(
        criteria="\n".join(f"{k}. {v}" for k, v in CRITERIA.items()),
        request=e.question[:3000], ncalls=len(e.tools), tools=tools, answer=e.answer[:7000],
    )
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [exe, "-p", "--model", model, "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
             "--setting-sources", "", "--output-format", "json", "--json-schema", json.dumps(SCHEMA)],
            input=prompt, capture_output=True, text=True, timeout=240,
            env={**__import__("os").environ, "SCA_VERIFY_NESTED": "1"},
        )
        outer = result_event(proc.stdout or "")
        if outer is None:
            return {}, "error:no_json", round(time.monotonic() - started, 1)
        payload = outer.get("structured_output") or json.loads(outer.get("result") or "{}")
        res = {int(v["id"]): {"verdict": v["verdict"], "evidence": v.get("evidence", ""), "by": "model"}
               for v in payload["verdicts"] if int(v["id"]) in CRITERIA}
        return res, "ok", round(time.monotonic() - started, 1)
    except Exception as exc:  # noqa: BLE001
        return {}, f"error:{type(exc).__name__}", round(time.monotonic() - started, 1)


def evaluate(e: Entry, model: str) -> dict[str, Any]:
    verdicts, status, sec = model_judge(e, model)
    for k, v in code_checks(e).items():
        if k not in verdicts or verdicts[k]["verdict"] != "violate":
            verdicts[k] = v
    content = {k: v for k, v in verdicts.items() if k != 7}
    return {
        "key": e.key, "question": e.question[:200], "status": status, "judge_sec": sec,
        "verdicts": {str(k): v for k, v in sorted(verdicts.items())},
        "violated": sorted(k for k, v in content.items() if v["verdict"] == "violate"),
    }


VIOLATION_LABELS = [
    ("2026-11-20", "08:33"), ("2026-11-21", "08:15"), ("2026-11-25", "20:53"), ("2026-11-26", "09:29"),
    ("2026-11-26", "12:22"), ("2026-11-26", "14:17"), ("2026-11-26", "14:50"), ("2026-11-26", "15:28"),
    ("2026-11-20", "08:35"), ("2026-11-21", "08:27"), ("2026-11-22", "17:15"), ("2026-11-23", "17:37"),
    ("2026-11-24", "14:19"), ("2026-11-25", "12:37"), ("2026-11-26", "10:20"), ("2026-11-26", "10:25"),
    ("2026-11-25", "20:13"), ("2026-11-26", "14:51"),
]


def _prev_in_thread(entries: list[Entry], i: int) -> Entry | None:
    for j in range(i - 1, -1, -1):
        if entries[j].thread == entries[i].thread and entries[j].channel == entries[i].channel:
            return entries[j]
    return None


def build_labels(
    entries: list[Entry], n_pass: int, seed: int,
) -> tuple[list[tuple[Entry, Entry]], list[tuple[Entry, Entry]]]:
    viol, missing = [], []
    for d, t in VIOLATION_LABELS:
        idx = [i for i, e in enumerate(entries) if e.date == d and e.time == t and e.asker == OWNER]
        pair = next(((entries[i], p) for i in idx if (p := _prev_in_thread(entries, i))), None)
        (viol.append(pair) if pair else missing.append(f"{d} {t}"))
    if missing:
        print("교정 정답 매칭 실패:", missing, file=sys.stderr)
    viol_keys = {p.key for _, p in viol}
    cands = []
    for i, e in enumerate(entries):
        if e.asker != OWNER or e.date < "2026-11-19" or len(e.question) > 300:
            continue
        p = _prev_in_thread(entries, i)
        if p and p.key not in viol_keys and p.asker == OWNER and not CORRECTION_RE.search(e.question):
            cands.append((e, p))
    random.Random(seed).shuffle(cands)
    return viol, cands[:n_pass]


def write_reviews(state: Path, results: list[dict[str, Any]]) -> None:
    with sqlite3.connect(state / "state.db") as db:
        for r in results:
            db.execute(
                "INSERT OR REPLACE INTO reviews(kind, channel, target_ts, at, result) VALUES ('criteria', ?, ?, ?, ?)",
                (r["key"].split("/")[0], r["key"], time.time(), json.dumps(r, ensure_ascii=False)),
            )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("bot")
    ap.add_argument("mode", choices=["label", "hourly"])
    ap.add_argument("--model", default="haiku")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--runs", type=int, default=2)
    ap.add_argument("--n-pass", type=int, default=30)
    args = ap.parse_args()
    if "CRITERIA_EVAL_OWNER" not in os.environ:
        print("CRITERIA_EVAL_OWNER 가 없어 자리표시자 소유자로 판정한다. 실제 소유자 ID 를 지정한다", file=sys.stderr)
    state = HOME / f".{args.bot}"
    out_dir = state / "criteria_eval"
    out_dir.mkdir(exist_ok=True)
    entries = load_entries(state)
    stamp = datetime.now(tz=KST).strftime("%Y%m%d-%H%M%S")

    if args.mode == "hourly":
        since = datetime.now(tz=KST) - timedelta(hours=1)
        recent = [
            e for e in entries
            if datetime.strptime(f"{e.date} {e.time}", "%Y-%m-%d %H:%M").replace(tzinfo=KST) >= since
        ]
        if not recent:
            print("직전 1시간 답 없음. 평가 건너뜀")
            return 0
        attach_tools(args.bot, state, recent)
        with ThreadPoolExecutor(args.workers) as ex:
            results = list(ex.map(lambda e: evaluate(e, args.model), recent))
        write_reviews(state, results)
        (out_dir / f"hourly-{stamp}.json").write_text(
            json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        print(f"평가 {len(results)}건, 위반 있는 답 {sum(bool(r['violated']) for r in results)}건")
        return 0

    viol, ok = build_labels(entries, args.n_pass, seed=0)
    targets = [p for _, p in viol] + [p for _, p in ok]
    attach_tools(args.bot, state, targets)
    labels = {p.key: "violate" for _, p in viol} | {p.key: "pass" for _, p in ok}
    runs = []
    for _ in range(args.runs):
        with ThreadPoolExecutor(args.workers) as ex:
            runs.append(list(ex.map(lambda e: evaluate(e, args.model), targets)))
    report: dict[str, Any] = {"model": args.model, "n_violate": len(viol), "n_pass": len(ok),
                              "tools_attached": sum(p.has_tools for p in targets), "runs": []}
    for res in runs:
        tp = sum(1 for r in res if labels[r["key"]] == "violate" and r["violated"])
        fp = sum(1 for r in res if labels[r["key"]] == "pass" and r["violated"])
        errs = sum(1 for r in res if r["status"] != "ok")
        report["runs"].append({"caught": tp, "false_flag": fp, "errors": errs,
                               "judge_sec_max": max(r["judge_sec"] for r in res)})
    a, b = runs[0], runs[-1]
    same = total = 0
    for ra, rb in zip(a, b, strict=False):
        for k in CRITERIA:
            va = ra["verdicts"].get(str(k), {}).get("verdict")
            vb = rb["verdicts"].get(str(k), {}).get("verdict")
            if va and vb:
                total += 1
                same += va == vb
    report["agreement"] = round(same / total, 3) if total else None
    report["pass_next_messages"] = [n.question[:80] for n, _ in ok]
    report["detail"] = [{"label": labels[r["key"]], **r} for r in runs[0]]
    path = out_dir / f"label-{args.model}-{stamp}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "detail"}, ensure_ascii=False, indent=1))
    print("결과 파일:", path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
