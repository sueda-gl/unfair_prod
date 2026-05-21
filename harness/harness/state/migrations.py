# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/hermes_state.py
# Modifications: cut to a small core — single SCHEMA_VERSION constant, declarative
# CREATE TABLE / CREATE INDEX / CREATE VIRTUAL TABLE statements, single migrate()
# entry point. Drops the version-chain migration ladder and the column-reconciliation
# machinery (we don't have existing data to upgrade). Adds agent_id column to every
# per-agent table per ADR-004. Adds origin_agent / origin_proposal forward-compat
# columns per ARCHITECTURE.md "Forward-compat hooks for v2 world extension".
"""Schema definitions and migrations for the tilegame-harness state DB.

The schema is small by design — v1 holds CLI sessions and message history.
Phase 4 adds the peer_messages table (see state-builder agent definition).

Migration philosophy: idempotent CREATE TABLE IF NOT EXISTS / CREATE INDEX
IF NOT EXISTS / CREATE VIRTUAL TABLE IF NOT EXISTS — the schema_version row
exists so future *data* migrations (row backfills) can gate on version, but
column additions are handled declaratively.
"""

import sqlite3

SCHEMA_VERSION = 2

# ---------------------------------------------------------------------------
# Schema DDL
# ---------------------------------------------------------------------------
# Every per-agent table carries an ``agent_id`` column (ADR-004 — shared DB
# with agent_id partitioning, not per-agent DBs). Indexes on (agent_id, ...)
# keep partitioned queries cheap.
#
# ``sessions.session_key`` holds the routing key the loop uses to look up an
# existing session for a given trigger source. In Phase 1 the format is
# ``agent:<agent_id>:cli:default``. Phase 3 (gateway) extends this to
# ``agent:<agent_id>:<platform>:<chat_type>:<chat_id>`` — same column, no
# migration needed.

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    session_key TEXT NOT NULL,
    source TEXT NOT NULL,
    trigger_source TEXT,
    started_at REAL NOT NULL,
    ended_at REAL,
    end_reason TEXT,
    message_count INTEGER NOT NULL DEFAULT 0,
    metadata TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    agent_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    tool_call_id TEXT,
    tool_calls TEXT,
    tool_name TEXT,
    timestamp REAL NOT NULL,
    token_count INTEGER,
    finish_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_sessions_agent ON sessions(agent_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_key ON sessions(session_key);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);
CREATE INDEX IF NOT EXISTS idx_messages_agent ON messages(agent_id, timestamp);

-- Scheduled wakes — agent-self-scheduled future trigger fires. One-shot only
-- (no recurring cron expressions). See ADR-010. Cross-process atomicity is
-- handled in :class:`ScheduledWakeStore.get_due_wakes` via BEGIN IMMEDIATE —
-- two scheduler instances can run side-by-side without double-firing.
CREATE TABLE IF NOT EXISTS scheduled_wakes (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    wake_at REAL NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    fired_at REAL,
    cancelled_at REAL
);

CREATE INDEX IF NOT EXISTS idx_scheduled_wakes_due
    ON scheduled_wakes(status, wake_at);
CREATE INDEX IF NOT EXISTS idx_scheduled_wakes_agent
    ON scheduled_wakes(agent_id, status);
"""

# FTS5 virtual table for message full-text search, mirroring messages.content.
# Pattern from hermes_state.py:253-276 — kept minimal (just content; tool_name /
# tool_calls indexing can be added later if/when search needs it). Triggers
# keep the index in sync on insert/update/delete.
FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(content);

CREATE TRIGGER IF NOT EXISTS messages_fts_insert AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (
        new.id, COALESCE(new.content, '')
    );
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_delete AFTER DELETE ON messages BEGIN
    DELETE FROM messages_fts WHERE rowid = old.id;
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_update AFTER UPDATE ON messages BEGIN
    DELETE FROM messages_fts WHERE rowid = old.id;
    INSERT INTO messages_fts(rowid, content) VALUES (
        new.id, COALESCE(new.content, '')
    );
END;
"""


def migrate(conn: sqlite3.Connection) -> None:
    """Create or upgrade the schema in-place.

    Idempotent: safe to call on every connect. Tables, indexes, and the FTS5
    virtual table are guarded with ``IF NOT EXISTS``. Records the current
    ``SCHEMA_VERSION`` in the ``schema_version`` table so future data
    migrations can gate on it.
    """
    cursor = conn.cursor()
    cursor.executescript(SCHEMA_SQL)
    # CREATE VIRTUAL TABLE IF NOT EXISTS for FTS5 is reliable in modern SQLite;
    # we still wrap in executescript for the triggers.
    cursor.executescript(FTS_SQL)

    cursor.execute("SELECT version FROM schema_version LIMIT 1")
    row = cursor.fetchone()
    if row is None:
        cursor.execute(
            "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,)
        )
    elif row[0] < SCHEMA_VERSION:
        cursor.execute(
            "UPDATE schema_version SET version = ?", (SCHEMA_VERSION,)
        )
    conn.commit()
