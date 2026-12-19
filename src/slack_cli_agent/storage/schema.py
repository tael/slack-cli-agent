"""Schema definition and migration steps.

Each version adds one step; an existing DB applies steps after its current
`user_version` in order. Fresh DBs and upgraded DBs go through the same path
and converge on the same schema.
"""

from __future__ import annotations

V1_INITIAL_SQL = """
CREATE TABLE jobs (
  id            INTEGER PRIMARY KEY,
  channel       TEXT    NOT NULL,
  thread_ts     TEXT    NOT NULL,
  message_ts    TEXT    NOT NULL,
  user_id       TEXT    NOT NULL,
  payload       TEXT    NOT NULL,
  status        TEXT    NOT NULL,
  worker_id     TEXT,
  heartbeat_ts  REAL,
  created_at    REAL    NOT NULL,
  started_at    REAL,
  finished_at   REAL,
  attempts      INTEGER NOT NULL DEFAULT 0,
  failure       TEXT,
  UNIQUE(channel, message_ts)
);
CREATE INDEX idx_jobs_pick ON jobs(status, thread_ts, created_at);
CREATE INDEX idx_jobs_heartbeat ON jobs(status, heartbeat_ts);

CREATE TABLE sessions (
  scope        TEXT NOT NULL,
  key          TEXT NOT NULL,
  session_id   TEXT NOT NULL,
  engine       TEXT NOT NULL,
  created_at   REAL NOT NULL,
  last_seen_ts TEXT NOT NULL DEFAULT '',
  updated_at   REAL NOT NULL,
  PRIMARY KEY (scope, key)
);

CREATE TABLE audit (
  id        INTEGER PRIMARY KEY,
  at        REAL NOT NULL,
  kind      TEXT NOT NULL,
  channel   TEXT NOT NULL DEFAULT '',
  thread_ts TEXT NOT NULL DEFAULT '',
  payload   TEXT NOT NULL
);
CREATE INDEX idx_audit_at ON audit(at);

CREATE TABLE reviews (
  kind      TEXT NOT NULL,
  channel   TEXT NOT NULL,
  target_ts TEXT NOT NULL,
  at        REAL NOT NULL,
  result    TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (kind, channel, target_ts)
);

CREATE TABLE watch_jobs (
  id         INTEGER PRIMARY KEY,
  channel    TEXT NOT NULL,
  thread_ts  TEXT NOT NULL,
  condition  TEXT NOT NULL,
  created_at REAL NOT NULL,
  last_run   REAL,
  done       INTEGER NOT NULL DEFAULT 0
);
"""


def _statements(script: str) -> tuple[str, ...]:
    """Split DDL into statements.

    Not using executescript because it auto-commits any transaction open
    before it runs, and each migration step needs to be atomic.
    """
    return tuple(s.strip() for s in script.split(";") if s.strip())


V2_SESSION_RUNTIME_SQL = """
ALTER TABLE sessions ADD COLUMN workdir TEXT NOT NULL DEFAULT '';
ALTER TABLE sessions ADD COLUMN model TEXT NOT NULL DEFAULT '';
"""
"""Persists the runtime environment (workdir, model) per conversation rather
than per speaker; existing rows stay valid via the empty-string default.
"""


V3_WATCH_JOB_CONTEXT_SQL = """
ALTER TABLE watch_jobs ADD COLUMN msg_ts TEXT NOT NULL DEFAULT '';
ALTER TABLE watch_jobs ADD COLUMN checks INTEGER NOT NULL DEFAULT 0;
ALTER TABLE watch_jobs ADD COLUMN trust_level INTEGER NOT NULL DEFAULT 0;
ALTER TABLE watch_jobs ADD COLUMN extra TEXT NOT NULL DEFAULT '';
"""
"""Stores the context a watch job was registered with.

msg_ts       the message carrying the watch-mark reaction, needed to remove
             that mark once the watch completes.
checks       number of checks so far, needed to enforce a check cap.
trust_level  permission level for running the check prompt (an IntEnum value;
             0 is GENERAL).
extra        JSON string for plugin-specific data that shouldn't be a core column.
"""


V4_CONNECTION_EPOCHS_SQL = """
CREATE TABLE connection_epochs (
  generation     INTEGER PRIMARY KEY AUTOINCREMENT,
  kind           TEXT    NOT NULL,
  connected_at   REAL    NOT NULL,
  gap_started_at REAL    NOT NULL,
  last_seen_at   REAL    NOT NULL,
  state          TEXT    NOT NULL DEFAULT 'PENDING',
  lease_owner    TEXT    NOT NULL DEFAULT '',
  lease_until    REAL,
  attempts       INTEGER NOT NULL DEFAULT 0,
  completed_at   REAL
);
CREATE INDEX idx_connection_epochs_state ON connection_epochs(state, generation);
"""
"""Ledger of socket connections, written by ingress and read by workers.

Ingress owns the socket, the worker runs catch-up, and nothing else carries
that fact across.

generation      monotonic, so reconnects don't collapse while a worker is busy
gap_started_at  last time the socket was known up before this epoch
last_seen_at    liveness mark for this epoch; becomes the next gap_started_at
lease_owner     several workers can run, so one claims the span at a time
"""

V5_WATCH_JOB_RUN_SQL = """
ALTER TABLE watch_jobs ADD COLUMN workdir TEXT NOT NULL DEFAULT '';
ALTER TABLE watch_jobs ADD COLUMN run_id TEXT NOT NULL DEFAULT '';
"""
"""Pins where a watch job's background work actually runs.

workdir  absolute working directory at registration time. The check runs
         later in another process; recomputing it from the current channel
         config would look in a different place if that config changed.
run_id   identifier for this job's result file.
"""


V6_WATCH_JOB_ACTIVE_UNIQUE_SQL = """
UPDATE watch_jobs SET done = 1 WHERE done = 0 AND msg_ts != '' AND id NOT IN (
  SELECT MIN(id) FROM watch_jobs WHERE done = 0 AND msg_ts != ''
  GROUP BY channel, msg_ts
);
CREATE UNIQUE INDEX idx_watch_jobs_active ON watch_jobs(channel, msg_ts)
  WHERE done = 0 AND msg_ts != '';
"""
"""At most one active watch per message.

The pipeline writes the watch row before the worker completes the original
job. A death in that window puts the job back in the queue and the rerun
registers a second watch for the same message, so the completion report goes
out twice.

The UPDATE runs first: an existing database can already hold duplicates, and
creating the index on top of them would fail and leave the bot unable to
start. The oldest active row is the one kept.

msg_ts = '' is excluded -- those rows point at no message, so two of them are
not the same watch.
"""


V7_WATCH_JOB_PENDING_REPORT_SQL = """
ALTER TABLE watch_jobs ADD COLUMN pending_report TEXT NOT NULL DEFAULT '';
"""
"""Holds a completion report whose Slack post failed.

Marking a job done and having its report delivered are two different events.
Tying them to one flag meant a failed post closed the job with the report
still unsent, and the watched message already carried the done mark -- so the
reader saw it finish and waited for a result that never came.

Empty means nothing is owed. The column carries the report body, which can
hold Slack conversations or file contents, so it stays out of logs and audit.
"""


V8_JOB_LEASE_SQL = """
ALTER TABLE jobs ADD COLUMN lease TEXT NOT NULL DEFAULT '';
"""
"""Identifies one claim of one job.

Fencing on (id, attempts) only held within a row's lifetime: jobs.id is the
rowid and gets reused after a purge, and attempts restarts at 0 there, so a
long-lived worker could close a different job that happened to land on the
same pair. The lease is generated per claim and never repeats.
"""


V9_ADMIN_CLAIMS_SQL = """
CREATE TABLE admin_claims (
  channel     TEXT NOT NULL,
  message_ts  TEXT NOT NULL,
  owner       TEXT NOT NULL,
  state       TEXT NOT NULL,
  claimed_at  REAL NOT NULL,
  finished_at REAL,
  failure     TEXT,
  PRIMARY KEY (channel, message_ts)
);
CREATE INDEX idx_admin_claims_state ON admin_claims(state, claimed_at);
"""
"""Which admin commands have already been run, shared across processes.

Ingress and the worker are separate processes, so the in-memory dedup record
does not cross between them. A normal request is protected by the jobs table's
UNIQUE(channel, message_ts), but an admin command never enters the queue and
left no trace at all until the reaction mark, which lands only after the
command has run.

A finished row is kept, not deleted: catch-up decides from the mark, and a
mark that failed to post would otherwise let the same command run again. The
retention has to outlast the catch-up window for that reason.
"""


V10_WATCH_JOB_DUE_AT_SQL = """
ALTER TABLE watch_jobs ADD COLUMN due_at REAL;
"""
"""Deadline for a `[[WATCH@YYYY-MM-DD: ...]]` promise, as an epoch timestamp.

NULL means no deadline — checked on the usual min-gap cadence, same as every
row written before this column existed. When set, `due()` leaves the job
alone until that time arrives, so a week-long promise doesn't get polled
every five minutes for nothing, and `expired()` measures the job's age from
the deadline rather than from registration — the waiting period before the
deadline must not eat into the time budget for giving up.
"""


V11_AWAITING_REPLY_SQL = """
CREATE TABLE awaiting_replies (
  channel    TEXT NOT NULL,
  thread_ts  TEXT NOT NULL,
  marked_at  REAL NOT NULL,
  PRIMARY KEY (channel, thread_ts)
);
"""
"""Per-thread "waiting on a human decision" flag, surviving a restart.

A short approval only reads as answering a pending decision, not a stray
reaction, when the bot's own last turn in that thread actually asked for
one — and the decision can come hours later, so this has to survive a
restart the same way a session record does. Overwritten on every turn
rather than explicitly cleared: a turn that isn't awaiting a reply removes
the row, so there is nothing to garbage-collect beyond what age (checked by
the reader, not stored) already excludes.
"""


V12_SHADOW_SQL = """
CREATE TABLE shadow_seen (
  source  TEXT PRIMARY KEY,
  last_ts TEXT NOT NULL
);
CREATE TABLE shadow_items (
  source     TEXT NOT NULL,
  ts         TEXT NOT NULL,
  payload    TEXT NOT NULL,
  updated_at REAL NOT NULL,
  PRIMARY KEY (source, ts)
);
"""
"""Shadow evaluation: how far each source
channel was read, and one row per mirrored question with its link post,
blind answer and verdict. A file rewritten whole by parallel answer threads
lost rows; a row per question does not."""


V13_SESSION_TIER_SQL = """
ALTER TABLE sessions ADD COLUMN tier TEXT NOT NULL DEFAULT '';
"""
"""The speaker tier of the turn that opened a session. A resumed engine
session keeps that turn's instructions, so a turn of another tier opens a new
session instead (session/manager.py). Existing rows get '' and are not
resumed by a turn that names its tier."""


V14_SESSION_CONTEXT_SQL = """
ALTER TABLE sessions ADD COLUMN mcp_servers TEXT NOT NULL DEFAULT '';
ALTER TABLE sessions ADD COLUMN last_context_tokens INTEGER NOT NULL DEFAULT 0;
"""
"""Context trimming. mcp_servers lists the MCP servers attached in this session so far
(comma separated, '*' for all, '' for no record), so a resumed turn keeps the tools the
earlier turns had. last_context_tokens holds the last turn's per-call context tokens, read
by the threshold reset in session/manager.py."""


V15_SESSION_PROMPT_FINGERPRINT_SQL = """
ALTER TABLE sessions ADD COLUMN prompt_fingerprint TEXT NOT NULL DEFAULT '';
"""
"""Fingerprint of the system instructions the session opened with. claude --resume does not
pick up --append-system-prompt, so an open session keeps its first turn's instructions even
after the instruction file changes. A turn with a different fingerprint opens a new session
(session/manager.py). Rows written before this column are '', and a claude turn that writes a
fingerprint does not inherit such a row."""


V16_WATCH_JOB_PROGRESS_SQL = """
ALTER TABLE watch_jobs ADD COLUMN report_due_at REAL;
ALTER TABLE watch_jobs ADD COLUMN reports_sent INTEGER NOT NULL DEFAULT 0;
"""
"""report_due_at is the next-check time the reply told the thread, as an epoch
timestamp; NULL on rows written before it existed, which never get an interim
report. It is separate from due_at, which gates `due()` and `expired()`.
reports_sent counts interim reports posted, to cap the noise per watch."""


V17_JOB_STOP_LEASE_SQL = """
ALTER TABLE jobs ADD COLUMN stop_lease TEXT NOT NULL DEFAULT '';
"""
"""The lease of the claim a user asked to stop; empty when nobody did.

A stop counts only while it equals the row's current lease. A claim gets a
fresh lease and a requeue clears it, so a stop aimed at one attempt never
carries over to the next without any reset on the claim paths.
"""


# Never edit an applied step; add a new one instead.
MIGRATIONS: tuple[tuple[int, str, tuple[str, ...]], ...] = (
    (1, "초기 스키마", _statements(V1_INITIAL_SQL)),
    (2, "세션에 실행 환경 컬럼 추가", _statements(V2_SESSION_RUNTIME_SQL)),
    (3, "감시 작업에 표식 대상·확인 횟수·권한 추가", _statements(V3_WATCH_JOB_CONTEXT_SQL)),
    (4, "소켓 연결 세대 원장 추가", _statements(V4_CONNECTION_EPOCHS_SQL)),
    (5, "감시 작업에 실행 자리와 결과 파일 이름 추가", _statements(V5_WATCH_JOB_RUN_SQL)),
    (6, "메시지당 활성 감시를 하나로 제한", _statements(V6_WATCH_JOB_ACTIVE_UNIQUE_SQL)),
    (7, "감시 완료 보고의 미발송분 보관", _statements(V7_WATCH_JOB_PENDING_REPORT_SQL)),
    (8, "작업 점유마다 고유한 표를 둔다", _statements(V8_JOB_LEASE_SQL)),
    (9, "관리 명령 점유 원장 추가", _statements(V9_ADMIN_CLAIMS_SQL)),
    (10, "감시 작업에 기한 추가", _statements(V10_WATCH_JOB_DUE_AT_SQL)),
    (11, "답 대기 중인 스레드 표시 추가", _statements(V11_AWAITING_REPLY_SQL)),
    (12, "그림자 평가 상태 추가", _statements(V12_SHADOW_SQL)),
    (13, "세션에 연 턴의 화자 등급 추가", _statements(V13_SESSION_TIER_SQL)),
    (14, "세션에 붙인 MCP 서버와 마지막 컨텍스트 토큰 추가", _statements(V14_SESSION_CONTEXT_SQL)),
    (15, "세션에 연 턴의 시스템 지침 지문 추가", _statements(V15_SESSION_PROMPT_FINGERPRINT_SQL)),
    (16, "감시 작업에 중간 보고 기한과 횟수 추가", _statements(V16_WATCH_JOB_PROGRESS_SQL)),
    (17, "작업에 사용자 중단 요청 표시 추가", _statements(V17_JOB_STOP_LEASE_SQL)),
)

SCHEMA_VERSION = MIGRATIONS[-1][0]
