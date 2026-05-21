# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/hermes_state.py
# Modifications:
#   - SessionDB scoped to v1 needs: create/end session, append/get messages,
#     metadata lookup, agent-partitioned listing. Cut Hermes' title/branch/
#     compression-chain/cost-tracking/anchored-view/bookend/lineage helpers —
#     they're features of Hermes' multi-platform gateway that don't apply
#     in our Phase 1 CLI-only world.
#   - Every per-agent table gains an ``agent_id`` column (ADR-004).
#   - threading.RLock instead of plain Lock (re-entrant: helps when an
#     ``append_message`` inside a callback re-enters from the same thread).
#   - BEGIN IMMEDIATE / COMMIT transaction pattern from hermes_state.py:375-425
#     kept (acquires the WAL write lock at txn start so contention surfaces
#     immediately) but dropped the retry/jitter loop — single-process v1.
#   - build_session_key() patterned on gateway/session.py:600-665 but cut
#     to the v1 cli-only format ``agent:<agent_id>:cli:default``; Phase 3
#     extends this without column changes.
"""Public state API for the tilegame-harness.

The :class:`SessionDB` is the single object the loop, memory, gateway, and
peer bus use to persist conversation data. Cross-agent queries are first-
class (every per-agent table carries ``agent_id`` per ADR-004), and
``session_key`` lets the loop look up "the live CLI session for agent
Alex" without scanning.
"""

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional, TypeVar

from harness.state.db import connect, default_db_path

logger = logging.getLogger(__name__)

T = TypeVar("T")

# v1 session-key format. Phase 3 (gateway-builder) extends this to include
# platform/chat_type/chat_id without breaking the column.
CLI_SOURCE = "cli"
CLI_CHAT = "default"


def build_session_key(
    agent_id: str,
    source: str = CLI_SOURCE,
    chat_id: str = CLI_CHAT,
) -> str:
    """Build a deterministic session key for an agent + trigger source.

    v1 format: ``agent:<agent_id>:cli:default`` (CLI-only). Phase 3 (gateway)
    will extend the format to ``agent:<agent_id>:<platform>:<chat_type>:<chat_id>``
    using the same column — no schema change required.

    Pattern from gateway/session.py:600-665 (Hermes' session-key builder).
    """
    return f"agent:{agent_id}:{source}:{chat_id}"


class SessionDB:
    """SQLite-backed session storage, partitioned by ``agent_id``.

    Thread-safe via an internal :class:`threading.RLock`. Each method
    acquires the lock for the duration of its work — reads as well as
    writes, because ``check_same_thread=False`` removes Python's
    connection-level guard.

    Lifecycle: create one instance per process, share it across the
    loop / memory / gateway. Call :meth:`close` on shutdown.
    """

    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path or default_db_path()
        # RLock — reentrant so a callback that calls back into the DB from
        # the same thread doesn't deadlock against an outer call.
        self._lock = threading.RLock()
        self._conn = connect(self.db_path)

    def close(self) -> None:
        """Close the underlying connection. Best-effort WAL checkpoint first."""
        with self._lock:
            if self._conn is None:
                return
            try:
                self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except Exception:
                # Checkpoint is best-effort — DELETE-mode connections don't
                # support it, and we don't care if it fails on shutdown.
                pass
            self._conn.close()
            self._conn = None

    # ------------------------------------------------------------------ #
    # Internal: write transaction wrapper
    # ------------------------------------------------------------------ #

    def _write(self, fn: Callable[..., T]) -> T:
        """Run ``fn(conn)`` inside a BEGIN IMMEDIATE / COMMIT transaction.

        Pattern from hermes_state.py:375-425. BEGIN IMMEDIATE acquires the
        WAL write lock at transaction start (not commit), so contention
        surfaces synchronously. On any exception inside ``fn`` we ROLLBACK
        then re-raise — we never leave a transaction half-open.
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(self._conn)
                self._conn.commit()
                return result
            except BaseException:
                try:
                    self._conn.rollback()
                except Exception:
                    pass
                raise

    # ------------------------------------------------------------------ #
    # Session lifecycle
    # ------------------------------------------------------------------ #

    def create_session(
        self,
        session_id: str,
        agent_id: str,
        source: str = CLI_SOURCE,
        session_key: Optional[str] = None,
        trigger_source: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> str:
        """Insert a new session row. Returns ``session_id``.

        ``session_key`` defaults to ``build_session_key(agent_id, source)``.
        ``trigger_source`` is the trigger that opened the session (heartbeat,
        webhook, owner_message, peer_message) — see ARCHITECTURE.md trigger
        model. ``metadata`` is free-form JSON for caller-specific extensions.

        Uses ``INSERT OR IGNORE`` so calling ``create_session`` twice with
        the same ``session_id`` is a no-op rather than an error — matches
        Hermes' ``ensure_session`` semantics (hermes_state.py:684-716).
        """
        key = session_key or build_session_key(agent_id, source)
        metadata_json = json.dumps(metadata) if metadata is not None else None
        started_at = time.time()

        def _do(conn):
            conn.execute(
                """
                INSERT OR IGNORE INTO sessions
                    (id, agent_id, session_key, source, trigger_source,
                     started_at, metadata)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    agent_id,
                    key,
                    source,
                    trigger_source,
                    started_at,
                    metadata_json,
                ),
            )

        self._write(_do)
        return session_id

    def end_session(self, session_id: str, end_reason: str) -> None:
        """Mark a session ended. First-end-wins; no-op if already ended.

        Pattern from hermes_state.py:717-733: a stale end_session call after
        a compression split or branch must not overwrite the original
        end_reason. ``WHERE ended_at IS NULL`` enforces this.
        """
        ended_at = time.time()

        def _do(conn):
            conn.execute(
                """
                UPDATE sessions
                SET ended_at = ?, end_reason = ?
                WHERE id = ? AND ended_at IS NULL
                """,
                (ended_at, end_reason, session_id),
            )

        self._write(_do)

    def get_session_metadata(self, session_id: str) -> Optional[dict[str, Any]]:
        """Return the session row as a dict, or None if missing.

        ``metadata`` is decoded from JSON. Caller can ignore the key if they
        don't care about it.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        if result.get("metadata"):
            try:
                result["metadata"] = json.loads(result["metadata"])
            except (json.JSONDecodeError, TypeError):
                logger.warning(
                    "session %s: metadata JSON decode failed; returning raw string",
                    session_id,
                )
        return result

    def find_session_by_key(
        self, agent_id: str, session_key: str
    ) -> Optional[dict[str, Any]]:
        """Return the most recent live session for an (agent_id, session_key) pair.

        The loop uses this on every trigger: given the trigger source's
        session_key, do we already have an open session for this agent? If
        yes, append to it. If no, create a new one. ``ended_at IS NULL``
        scopes to live sessions only.
        """
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM sessions
                WHERE agent_id = ?
                  AND session_key = ?
                  AND ended_at IS NULL
                ORDER BY started_at DESC
                LIMIT 1
                """,
                (agent_id, session_key),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        if result.get("metadata"):
            try:
                result["metadata"] = json.loads(result["metadata"])
            except (json.JSONDecodeError, TypeError):
                pass
        return result

    def list_sessions_for_agent(
        self,
        agent_id: str,
        limit: int = 50,
        include_ended: bool = True,
    ) -> list[dict[str, Any]]:
        """Return sessions for a single agent, newest first.

        ``agent_id`` partitioning means this is an index lookup, not a scan.
        """
        if include_ended:
            sql = (
                "SELECT * FROM sessions WHERE agent_id = ? "
                "ORDER BY started_at DESC LIMIT ?"
            )
            params: tuple = (agent_id, limit)
        else:
            sql = (
                "SELECT * FROM sessions WHERE agent_id = ? AND ended_at IS NULL "
                "ORDER BY started_at DESC LIMIT ?"
            )
            params = (agent_id, limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ #
    # Message storage
    # ------------------------------------------------------------------ #

    def append_message(
        self,
        session_id: str,
        agent_id: str,
        role: str,
        content: Optional[str] = None,
        tool_name: Optional[str] = None,
        tool_calls: Any = None,
        tool_call_id: Optional[str] = None,
        token_count: Optional[int] = None,
        finish_reason: Optional[str] = None,
    ) -> int:
        """Append a message to a session. Returns the row id.

        Also bumps ``sessions.message_count``. ``tool_calls`` is serialized
        to JSON if non-None — sqlite3 cannot bind list/dict parameters
        directly (see hermes_state.py:1469 for the same constraint).

        ``agent_id`` is stored on the message row even though it is
        derivable from the session — denormalizing keeps the per-agent
        message index (``idx_messages_agent``) usable without a join,
        which matters for "show me Alex's recent messages across all
        sessions" queries the memory provider will run in Phase 1.
        """
        tool_calls_json = json.dumps(tool_calls) if tool_calls is not None else None
        timestamp = time.time()

        def _do(conn) -> int:
            cursor = conn.execute(
                """
                INSERT INTO messages
                    (session_id, agent_id, role, content, tool_call_id,
                     tool_calls, tool_name, timestamp, token_count, finish_reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    agent_id,
                    role,
                    content,
                    tool_call_id,
                    tool_calls_json,
                    tool_name,
                    timestamp,
                    token_count,
                    finish_reason,
                ),
            )
            msg_id = cursor.lastrowid
            conn.execute(
                "UPDATE sessions SET message_count = message_count + 1 WHERE id = ?",
                (session_id,),
            )
            return msg_id

        return self._write(_do)

    def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        """Return all messages for a session, oldest first.

        ``tool_calls`` is deserialized back from JSON. ``ORDER BY id``
        (not timestamp) — id is monotonic, timestamps can collide on
        fast batches.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY id",
                (session_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            msg = dict(row)
            if msg.get("tool_calls"):
                try:
                    msg["tool_calls"] = json.loads(msg["tool_calls"])
                except (json.JSONDecodeError, TypeError):
                    logger.warning(
                        "message %s: tool_calls JSON decode failed; returning []",
                        msg.get("id"),
                    )
                    msg["tool_calls"] = []
            result.append(msg)
        return result

    def get_recent_messages_for_agent(
        self,
        agent_id: str,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return the most recent messages across every session for one agent.

        Used by memory providers (Phase 1 memory-builder) to seed context
        with the agent's recent activity, regardless of which session they
        landed in. Returned in chronological order (oldest first).
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM messages
                WHERE agent_id = ?
                ORDER BY timestamp DESC, id DESC
                LIMIT ?
                """,
                (agent_id, limit),
            ).fetchall()
        # Reverse so caller gets oldest-first chronological order.
        result: list[dict[str, Any]] = []
        for row in reversed(rows):
            msg = dict(row)
            if msg.get("tool_calls"):
                try:
                    msg["tool_calls"] = json.loads(msg["tool_calls"])
                except (json.JSONDecodeError, TypeError):
                    msg["tool_calls"] = []
            result.append(msg)
        return result
