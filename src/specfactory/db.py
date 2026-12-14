"""SQLite schema and the task state machine."""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS specs (
    id          INTEGER PRIMARY KEY,
    issue_id    TEXT UNIQUE NOT NULL,      -- Linear issue id
    line        TEXT NOT NULL,
    risk_class  TEXT NOT NULL CHECK (risk_class IN ('low','medium','high')),
    -- new | planning | awaiting_approval | needs_answers | approved | done | failed
    status      TEXT NOT NULL DEFAULT 'new',
    title       TEXT NOT NULL DEFAULT '',
    body        TEXT NOT NULL,
    questions   TEXT NOT NULL DEFAULT '[]',
    source_path TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS tasks (
    id             INTEGER PRIMARY KEY,
    spec_id        INTEGER NOT NULL REFERENCES specs(id),
    issue_id       TEXT UNIQUE,            -- Linear sub-issue id
    title          TEXT NOT NULL,
    instructions   TEXT NOT NULL DEFAULT '',
    files_in_play  TEXT NOT NULL,          -- JSON list
    depends_on     TEXT NOT NULL DEFAULT '[]',  -- JSON list of task ids
    state          TEXT NOT NULL DEFAULT 'queued',
    base_sha       TEXT,
    workspace      TEXT,
    feedback       TEXT,                   -- reason fed to the next attempt
    round_base     INTEGER NOT NULL DEFAULT 0,  -- attempts before the current feedback round
    branch         TEXT UNIQUE,            -- idempotency key for publishing
    pr_number      INTEGER,
    pr_url         TEXT,
    updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS attempts (
    id             INTEGER PRIMARY KEY,
    task_id        INTEGER NOT NULL REFERENCES tasks(id),
    n              INTEGER NOT NULL,
    model          TEXT NOT NULL,
    steps          INTEGER DEFAULT 0,
    output_tokens  INTEGER DEFAULT 0,
    minutes        REAL DEFAULT 0,
    result         TEXT,                   -- pass | gate_fail | review_fail | aborted | error
    feedback       TEXT,                   -- failure reason fed to the next attempt
    trace_path     TEXT,
    started_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (task_id, n)
);

CREATE TABLE IF NOT EXISTS gate_results (
    id               INTEGER PRIMARY KEY,
    attempt_id       INTEGER NOT NULL REFERENCES attempts(id),
    gate             TEXT NOT NULL,
    result           TEXT NOT NULL,        -- pass | fail | skip
    failed_category  TEXT,
    detail           TEXT                  -- agent-safe message only
);

CREATE TABLE IF NOT EXISTS reviews (
    id               INTEGER PRIMARY KEY,
    attempt_id       INTEGER NOT NULL REFERENCES attempts(id),
    verdict          TEXT NOT NULL CHECK (verdict IN ('approve','request_changes')),
    blocking_issues  TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS model_calls (
    id             INTEGER PRIMARY KEY,
    attempt_id     INTEGER REFERENCES attempts(id),
    role           TEXT NOT NULL,
    input_tokens   INTEGER,
    output_tokens  INTEGER,
    latency_ms     INTEGER,
    at             TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS control (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);
INSERT OR IGNORE INTO control VALUES ('paused', '0');
"""

# Allowed task state transitions.
TRANSITIONS: dict[str, set[str]] = {
    "planned":     {"queued"},                            # human approved the plan
    "queued":      {"running", "needs_human", "superseded"},
    "running":     {"gated", "queued", "needs_human"},   # queued = retry or crash recovery
    "gated":       {"reviewed", "queued", "needs_human"},
    "reviewed":    {"pr_open", "queued", "needs_human"},
    "pr_open":     {"merged", "queued", "needs_human"},  # queued = review comment
    "needs_human": {"queued", "superseded"},          # superseded = split into new tasks
    "merged":      set(),
    "superseded":  set(),
}


class InvalidTransition(Exception):
    pass


# Columns added after the first deploy: (table, column, declaration). Applied on connect.
MIGRATIONS = [
    ("tasks", "round_base", "INTEGER NOT NULL DEFAULT 0"),
    ("tasks", "linear_state", "TEXT"),        # last workflow state pushed to the sub-issue
    ("specs", "url", "TEXT"),                 # Linear issue URL
    ("specs", "linear_status", "TEXT"),       # last spec status mirrored to Linear
    ("specs", "linear_seen_at", "TEXT"),      # newest human comment already consumed
    ("specs", "linear_uuid", "TEXT"),
    ("tasks", "linear_uuid", "TEXT"),
]


def connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for table, col, decl in MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    return conn


def transition(conn: sqlite3.Connection, task_id: int, new: str) -> None:
    """Atomically move a task to a new state, enforcing TRANSITIONS."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT state FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        if new not in TRANSITIONS[row["state"]]:
            raise InvalidTransition(f"task {task_id}: {row['state']} -> {new}")
        conn.execute(
            "UPDATE tasks SET state=?, updated_at=datetime('now') WHERE id=?",
            (new, task_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def is_paused(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT value FROM control WHERE key='paused'").fetchone()[0] == "1"


def set_paused(conn: sqlite3.Connection, paused: bool) -> None:
    conn.execute("UPDATE control SET value=? WHERE key='paused'", ("1" if paused else "0",))


def approve_spec(conn: sqlite3.Connection, spec_id: int) -> int:
    """Human approved the plan: queue its planned tasks."""
    n = conn.execute("UPDATE tasks SET state='queued', updated_at=datetime('now') "
                     "WHERE spec_id=? AND state='planned'", (spec_id,)).rowcount
    conn.execute("UPDATE specs SET status='approved' WHERE id=?", (spec_id,))
    return n
