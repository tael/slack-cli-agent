# Median cache_read_input_tokens per worker session; args: start end (KST dates).
import argparse
import collections
import glob
import json
import os
import statistics
from datetime import datetime

from slack_cli_agent.core.timezones import KST

_parser = argparse.ArgumentParser(description=__doc__)
_parser.add_argument("--projects-dir", required=True, help="Claude project dir holding session logs")
_parser.add_argument("start", help="KST date, inclusive")
_parser.add_argument("end", help="KST date, inclusive")
_args = _parser.parse_args()
ROOT = os.path.expanduser(_args.projects_dir)
START, END = _args.start, _args.end


def kday(ts):
    return datetime.fromisoformat(ts).astimezone(KST).strftime("%Y-%m-%d")


stats = collections.Counter()
sessions = []  # (agentType, session_sum, n_requests, per_request list)
for jf in sorted(glob.glob(os.path.join(ROOT, "*", "subagents", "agent-*.jsonl"))):
    stats["files_total"] += 1
    meta_p = jf[: -len(".jsonl")] + ".meta.json"
    atype = None
    if os.path.exists(meta_p):
        try:
            with open(meta_p, encoding="utf-8") as mf:
                atype = json.load(mf).get("agentType")
        except (OSError, ValueError):
            stats["meta_parse_fail"] += 1
    else:
        stats["meta_missing"] += 1
    reqs = {}  # requestId -> max cache_read
    first_ts = None
    bad = 0
    try:
        with open(jf, encoding="utf-8") as f:
            for line in f:
                try:
                    o = json.loads(line)
                except ValueError:
                    bad += 1
                    continue
                ts = o.get("timestamp")
                if ts and (first_ts is None or ts < first_ts):
                    first_ts = ts
                if o.get("type") != "assistant":
                    continue
                msg = o.get("message") or {}
                u = msg.get("usage")
                rid = o.get("requestId") or o.get("uuid")
                if not isinstance(u, dict) or "cache_read_input_tokens" not in u:
                    stats["assistant_line_no_usage"] += 1
                    continue
                v = int(u["cache_read_input_tokens"])
                reqs[rid] = max(reqs.get(rid, -1), v)
    except OSError:
        stats["file_read_fail"] += 1
        continue
    stats["json_line_parse_fail"] += bad
    if not reqs or first_ts is None:
        stats["no_assistant_usage_session"] += 1
        continue
    day = kday(first_ts)
    if not (START <= day <= END):
        stats["out_of_range_session"] += 1
        continue
    stats["in_range_session"] += 1
    sessions.append((atype or "UNKNOWN", sum(reqs.values()), len(reqs), list(reqs.values())))


def med(xs):
    return statistics.median(xs) if xs else None


print("PERIOD_KST", START, END)
print("STATS", dict(stats))
by = collections.defaultdict(list)
for t, s, _n, _ in sessions:
    by[t].append(s)
print("PER_SESSION_MEDIAN (session = one subagent file, value = sum of cache_read over its requestIds)")
for t in sorted(by, key=lambda k: -len(by[k])):
    print(f"  {t}: median={med(by[t])} n_sessions={len(by[t])}")
print(f"  ALL: median={med([s for _, s, _, _ in sessions])} n_sessions={len(sessions)}")
reqby = collections.defaultdict(list)
for t, _, _, rl in sessions:
    reqby[t].extend(rl)
print("PER_REQUEST_MEDIAN (value = cache_read per requestId)")
for t in sorted(reqby, key=lambda k: -len(reqby[k])):
    print(f"  {t}: median={med(reqby[t])} n_requests={len(reqby[t])}")
allr = [x for v in reqby.values() for x in v]
print(f"  ALL: median={med(allr)} n_requests={len(allr)}")
