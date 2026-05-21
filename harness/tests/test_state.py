"""Tests for the state layer (harness.state).

Coverage:
- DB creation, schema version, journal-mode (WAL on local FS).
- Session lifecycle: create, end, idempotent re-create, metadata round-trip.
- Message append/retrieve including tool_calls JSON round-trip.
- agent_id partitioning: two agents in one DB don't see each other's rows
  (ADR-004 — shared DB with agent_id column).
- session_key lookup (live-session-by-key, used by the trigger loop).
- FTS5 smoke test: virtual table + triggers populate on insert, search hits.
- WAL fallback detection: the marker list correctly catches the documented
  network-FS error strings.
- ``TILEGAME_HOME`` env-var override drives ``default_db_path()``.
"""

import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from harness.state import (
    CLI_SOURCE,
    SCHEMA_VERSION,
    SessionDB,
    build_session_key,
    default_db_path,
    get_tilegame_home,
)
from harness.state.db import _WAL_INCOMPAT_MARKERS, apply_wal_with_fallback, connect


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """A fresh state.db path under a per-test tmp dir."""
    return tmp_path / "state.db"


@pytest.fixture
def db(db_path: Path):
    """A SessionDB opened on an isolated tmp file. Closed at teardown."""
    sdb = SessionDB(db_path)
    try:
        yield sdb
    finally:
        sdb.close()


# --------------------------------------------------------------------------- #
# DB initialization
# --------------------------------------------------------------------------- #


def test_connect_creates_parent_dir_and_db_file(tmp_path: Path):
    nested = tmp_path / "nested" / "subdir" / "state.db"
    assert not nested.parent.exists()
    conn = connect(nested)
    try:
        assert nested.exists()
        assert nested.parent.is_dir()
    finally:
        conn.close()


def test_journal_mode_is_wal_on_local_fs(db: SessionDB):
    """On a local tmpfs/APFS path WAL must succeed (fallback is for NFS only)."""
    mode = db._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"


def test_foreign_keys_enabled(db: SessionDB):
    row = db._conn.execute("PRAGMA foreign_keys").fetchone()
    assert row[0] == 1


def test_schema_version_recorded(db: SessionDB):
    row = db._conn.execute("SELECT version FROM schema_version").fetchone()
    assert row["version"] == SCHEMA_VERSION


def test_migrate_is_idempotent(db_path: Path):
    """Opening, closing, reopening the same DB must not fail or duplicate state."""
    SessionDB(db_path).close()
    SessionDB(db_path).close()
    db = SessionDB(db_path)
    try:
        rows = db._conn.execute(
            "SELECT version FROM schema_version"
        ).fetchall()
        assert len(rows) == 1
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# WAL fallback detection
# --------------------------------------------------------------------------- #


class _FakeConn:
    """Minimal sqlite3.Connection stub for testing apply_wal_with_fallback."""

    def __init__(self, fail_with: str | None):
        self.fail_with = fail_with
        self.calls: list[str] = []

    def execute(self, sql: str):
        self.calls.append(sql)
        if "journal_mode=WAL" in sql and self.fail_with is not None:
            raise sqlite3.OperationalError(self.fail_with)
        return self


@pytest.mark.parametrize("marker", _WAL_INCOMPAT_MARKERS)
def test_apply_wal_with_fallback_handles_known_markers(marker):
    """All documented NFS/SMB/FUSE markers must trigger the DELETE fallback."""
    conn = _FakeConn(fail_with=f"sqlite locking failure: {marker}")
    result = apply_wal_with_fallback(conn)  # type: ignore[arg-type]
    assert result == "delete"
    assert any("journal_mode=DELETE" in c for c in conn.calls)


def test_apply_wal_with_fallback_propagates_unrelated_errors():
    conn = _FakeConn(fail_with="syntax error near 'WAL'")
    with pytest.raises(sqlite3.OperationalError):
        apply_wal_with_fallback(conn)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Home / default path resolution
# --------------------------------------------------------------------------- #


def test_tilegame_home_env_var_override(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path / "custom"))
    assert get_tilegame_home() == tmp_path / "custom"
    assert default_db_path() == tmp_path / "custom" / "state.db"


def test_tilegame_home_default_when_unset(monkeypatch):
    monkeypatch.delenv("TILEGAME_HOME", raising=False)
    assert get_tilegame_home() == Path.home() / ".tilegame"


# --------------------------------------------------------------------------- #
# Session key
# --------------------------------------------------------------------------- #


def test_build_session_key_default_cli_format():
    assert build_session_key("alex") == "agent:alex:cli:default"


def test_build_session_key_extensible():
    """Phase-3 callers can build longer keys using the same builder."""
    assert (
        build_session_key("alex", source="telegram", chat_id="123")
        == "agent:alex:telegram:123"
    )


# --------------------------------------------------------------------------- #
# Session lifecycle
# --------------------------------------------------------------------------- #


def test_create_and_get_session(db: SessionDB):
    db.create_session("s1", agent_id="alex", trigger_source="heartbeat")
    meta = db.get_session_metadata("s1")
    assert meta is not None
    assert meta["id"] == "s1"
    assert meta["agent_id"] == "alex"
    assert meta["source"] == CLI_SOURCE
    assert meta["trigger_source"] == "heartbeat"
    assert meta["ended_at"] is None
    assert meta["session_key"] == "agent:alex:cli:default"


def test_get_session_metadata_missing_returns_none(db: SessionDB):
    assert db.get_session_metadata("does-not-exist") is None


def test_create_session_is_idempotent(db: SessionDB):
    """INSERT OR IGNORE semantics — duplicate create_session is a no-op, not an error."""
    db.create_session("s1", agent_id="alex")
    db.create_session("s1", agent_id="alex", trigger_source="webhook")
    meta = db.get_session_metadata("s1")
    # First create wins — the second's trigger_source is ignored.
    assert meta["trigger_source"] is None


def test_session_metadata_json_round_trip(db: SessionDB):
    payload = {"k1": "v1", "nested": {"depth": 2, "list": [1, 2, 3]}}
    db.create_session("s1", agent_id="alex", metadata=payload)
    meta = db.get_session_metadata("s1")
    assert meta["metadata"] == payload


def test_end_session_marks_ended(db: SessionDB):
    db.create_session("s1", agent_id="alex")
    db.end_session("s1", end_reason="user_quit")
    meta = db.get_session_metadata("s1")
    assert meta["end_reason"] == "user_quit"
    assert meta["ended_at"] is not None


def test_end_session_first_wins(db: SessionDB):
    """A second end_session call must not overwrite the first end_reason."""
    db.create_session("s1", agent_id="alex")
    db.end_session("s1", end_reason="user_quit")
    first_meta = db.get_session_metadata("s1")
    db.end_session("s1", end_reason="timeout")
    second_meta = db.get_session_metadata("s1")
    assert second_meta["end_reason"] == "user_quit"
    assert second_meta["ended_at"] == first_meta["ended_at"]


def test_find_session_by_key_returns_live_session(db: SessionDB):
    db.create_session(
        "s1", agent_id="alex", session_key="agent:alex:cli:default"
    )
    found = db.find_session_by_key("alex", "agent:alex:cli:default")
    assert found is not None
    assert found["id"] == "s1"


def test_find_session_by_key_ignores_ended_sessions(db: SessionDB):
    db.create_session(
        "s1", agent_id="alex", session_key="agent:alex:cli:default"
    )
    db.end_session("s1", end_reason="user_quit")
    assert db.find_session_by_key("alex", "agent:alex:cli:default") is None


def test_find_session_by_key_returns_newest_when_multiple_live(db: SessionDB):
    db.create_session(
        "s_old", agent_id="alex", session_key="agent:alex:cli:default"
    )
    # Force a distinct started_at to make the ORDER BY decisive.
    time.sleep(0.01)
    db.create_session(
        "s_new", agent_id="alex", session_key="agent:alex:cli:default"
    )
    found = db.find_session_by_key("alex", "agent:alex:cli:default")
    assert found["id"] == "s_new"


def test_list_sessions_for_agent_returns_newest_first(db: SessionDB):
    db.create_session("s1", agent_id="alex")
    time.sleep(0.01)
    db.create_session("s2", agent_id="alex")
    time.sleep(0.01)
    db.create_session("s3", agent_id="alex")
    rows = db.list_sessions_for_agent("alex")
    assert [r["id"] for r in rows] == ["s3", "s2", "s1"]


def test_list_sessions_for_agent_include_ended_flag(db: SessionDB):
    db.create_session("s1", agent_id="alex")
    db.end_session("s1", end_reason="user_quit")
    db.create_session("s2", agent_id="alex")
    open_only = db.list_sessions_for_agent("alex", include_ended=False)
    assert [r["id"] for r in open_only] == ["s2"]
    all_rows = db.list_sessions_for_agent("alex", include_ended=True)
    assert {r["id"] for r in all_rows} == {"s1", "s2"}


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #


def test_append_message_and_get(db: SessionDB):
    db.create_session("s1", agent_id="alex")
    db.append_message("s1", agent_id="alex", role="user", content="hello")
    db.append_message("s1", agent_id="alex", role="assistant", content="hi back")
    msgs = db.get_messages("s1")
    assert len(msgs) == 2
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert [m["content"] for m in msgs] == ["hello", "hi back"]


def test_append_message_increments_message_count(db: SessionDB):
    db.create_session("s1", agent_id="alex")
    db.append_message("s1", agent_id="alex", role="user", content="a")
    db.append_message("s1", agent_id="alex", role="user", content="b")
    meta = db.get_session_metadata("s1")
    assert meta["message_count"] == 2


def test_append_message_tool_calls_json_round_trip(db: SessionDB):
    db.create_session("s1", agent_id="alex")
    tool_calls = [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "http_call", "arguments": '{"url": "x"}'},
        }
    ]
    db.append_message(
        "s1",
        agent_id="alex",
        role="assistant",
        tool_calls=tool_calls,
        finish_reason="tool_calls",
    )
    msgs = db.get_messages("s1")
    assert msgs[0]["tool_calls"] == tool_calls
    assert msgs[0]["finish_reason"] == "tool_calls"


def test_get_recent_messages_for_agent_across_sessions(db: SessionDB):
    db.create_session("s1", agent_id="alex")
    db.create_session("s2", agent_id="alex")
    db.append_message("s1", agent_id="alex", role="user", content="m1")
    time.sleep(0.01)
    db.append_message("s2", agent_id="alex", role="user", content="m2")
    time.sleep(0.01)
    db.append_message("s1", agent_id="alex", role="user", content="m3")
    msgs = db.get_recent_messages_for_agent("alex", limit=10)
    # Chronological order, oldest first.
    assert [m["content"] for m in msgs] == ["m1", "m2", "m3"]


def test_get_recent_messages_for_agent_respects_limit(db: SessionDB):
    db.create_session("s1", agent_id="alex")
    for i in range(5):
        db.append_message("s1", agent_id="alex", role="user", content=f"m{i}")
    msgs = db.get_recent_messages_for_agent("alex", limit=2)
    assert [m["content"] for m in msgs] == ["m3", "m4"]


# --------------------------------------------------------------------------- #
# agent_id partitioning (ADR-004)
# --------------------------------------------------------------------------- #


def test_multi_agent_partitioning_sessions(db: SessionDB):
    db.create_session("s_alex", agent_id="alex")
    db.create_session("s_sam", agent_id="sam")
    alex_rows = db.list_sessions_for_agent("alex")
    sam_rows = db.list_sessions_for_agent("sam")
    assert [r["id"] for r in alex_rows] == ["s_alex"]
    assert [r["id"] for r in sam_rows] == ["s_sam"]


def test_multi_agent_partitioning_messages(db: SessionDB):
    db.create_session("s_alex", agent_id="alex")
    db.create_session("s_sam", agent_id="sam")
    db.append_message(
        "s_alex", agent_id="alex", role="user", content="alex says hi"
    )
    db.append_message("s_sam", agent_id="sam", role="user", content="sam says yo")

    alex_msgs = db.get_recent_messages_for_agent("alex")
    sam_msgs = db.get_recent_messages_for_agent("sam")
    assert [m["content"] for m in alex_msgs] == ["alex says hi"]
    assert [m["content"] for m in sam_msgs] == ["sam says yo"]


def test_multi_agent_partitioning_find_by_key(db: SessionDB):
    """Same session_key under different agent_ids resolves independently."""
    db.create_session(
        "s_alex", agent_id="alex", session_key="agent:alex:cli:default"
    )
    db.create_session(
        "s_sam", agent_id="sam", session_key="agent:sam:cli:default"
    )
    assert db.find_session_by_key("alex", "agent:alex:cli:default")["id"] == "s_alex"
    assert db.find_session_by_key("sam", "agent:sam:cli:default")["id"] == "s_sam"
    # No leakage on mismatched (agent, key) pairs.
    assert db.find_session_by_key("alex", "agent:sam:cli:default") is None


# --------------------------------------------------------------------------- #
# FTS5 smoke test
# --------------------------------------------------------------------------- #


def test_fts5_virtual_table_exists(db: SessionDB):
    """messages_fts must be present after migrate()."""
    row = db._conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='messages_fts'"
    ).fetchone()
    assert row is not None


def test_fts5_indexes_inserts(db: SessionDB):
    db.create_session("s1", agent_id="alex")
    db.append_message(
        "s1",
        agent_id="alex",
        role="user",
        content="the quick brown fox jumps over the lazy dog",
    )
    hits = db._conn.execute(
        "SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?", ("brown fox",)
    ).fetchall()
    assert len(hits) == 1


def test_fts5_search_returns_message_id(db: SessionDB):
    db.create_session("s1", agent_id="alex")
    db.append_message("s1", agent_id="alex", role="user", content="apples and oranges")
    db.append_message("s1", agent_id="alex", role="user", content="bananas and pears")
    rows = db._conn.execute(
        """
        SELECT m.id, m.content
        FROM messages_fts f
        JOIN messages m ON m.id = f.rowid
        WHERE f.messages_fts MATCH ?
        """,
        ("oranges",),
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["content"] == "apples and oranges"


def test_fts5_delete_trigger_keeps_index_in_sync(db: SessionDB):
    """Direct DELETE on messages must propagate to messages_fts via trigger."""
    db.create_session("s1", agent_id="alex")
    db.append_message("s1", agent_id="alex", role="user", content="ephemeral text")
    db._conn.execute("BEGIN IMMEDIATE")
    db._conn.execute("DELETE FROM messages WHERE content = ?", ("ephemeral text",))
    db._conn.commit()
    hits = db._conn.execute(
        "SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?", ("ephemeral",)
    ).fetchall()
    assert hits == []


# --------------------------------------------------------------------------- #
# Thread safety smoke test
# --------------------------------------------------------------------------- #


def test_concurrent_appends_from_threads(db: SessionDB):
    """RLock + BEGIN IMMEDIATE must serialize writes from multiple threads."""
    db.create_session("s1", agent_id="alex")
    errors: list[BaseException] = []

    def worker(start: int):
        try:
            for i in range(20):
                db.append_message(
                    "s1",
                    agent_id="alex",
                    role="user",
                    content=f"t{start}-m{i}",
                )
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    msgs = db.get_messages("s1")
    assert len(msgs) == 80
    meta = db.get_session_metadata("s1")
    assert meta["message_count"] == 80
